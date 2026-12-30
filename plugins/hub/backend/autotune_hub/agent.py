"""Baseline Hub runs, as the agent API describes them.

A Hub submission's run is described from what the Hub froze when it
harvested the result (the measurement) and from its track: the launch config
it was measured with, the module verdicts and metrics the board ranks on, the
track's SLO and quality floors, and the track as the run's comparison group,
so two entries of one track compare by the track's rules.
"""

from __future__ import annotations

from typing import Any

from app.plugin_api import (
    BenchmarkPlatformOut,
    Campaign,
    Gate,
    Run,
    RunGroup,
    RunOverlay,
    SelectorRefused,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_hub import board
from autotune_hub.launch import launch_config_of
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineTrack,
    entry_of_run,
)


def hub_rows(
    session: Session, run: Run, campaign: Campaign | None
) -> tuple[BaselineMeasurement | None, BaselineSubmission | None, BaselineTrack | None]:
    """The measurement, submission and track a run came through, if any."""
    measurement = session.scalars(
        select(BaselineMeasurement)
        .where(BaselineMeasurement.run_id == run.id)
        .order_by(BaselineMeasurement.id.desc())
        .limit(1)
    ).first()
    submission = None
    if measurement is not None:
        submission = session.get(BaselineSubmission, measurement.submission_id)
    else:
        # A submission still running, or one whose harvest failed: its job
        # (or, before jobs, its hidden campaign) is the link.
        submission = entry_of_run(session, run)
    track_id = (measurement.track_id if measurement else None) or (
        submission.track_id if submission else None
    )
    track = session.get(BaselineTrack, track_id) if track_id else None
    return measurement, submission, track


def track_group(track: BaselineTrack) -> RunGroup:
    return RunGroup(
        kind="track",
        slug=track.slug,
        name=track.name,
        model_name=track.model_name,
        served_model_name=track.served_model_name,
        precision=track.precision or "",
        gpu_type=track.gpu_type,
        page_path=f"/baseline-hub/tracks/{track.slug}",
    )


def track_platform(track: BaselineTrack) -> BenchmarkPlatformOut:
    """What the Hub keeps about a track's benchmark: its ranking metric, SLO,
    quality floors, and the board's own settings."""
    return BenchmarkPlatformOut(
        ranking_metric=track.ranking_metric or "",
        slo=dict(track.slo or {}),
        gate_text=track.gate_description() if track.slo else "",
        max_run_minutes=track.max_run_minutes,
        quality_floors={k: float(v) for k, v in (track.quality_floors or {}).items()},
        extensions={
            "track_slug": track.slug,
            "template": track.template or "",
            "reference": dict(track.reference or {}),
            "board_columns": [c for c in (track.board_columns or []) if isinstance(c, dict)],
        },
    )


def run_overlay(session: Session, run: Run, campaign: Campaign | None) -> RunOverlay | None:
    """Plugin hook: what the Hub knows about this run."""
    measurement, sub, track = hub_rows(session, run, campaign)
    if measurement is None and sub is None and track is None:
        return None
    overlay = RunOverlay()
    floors = dict(track.quality_floors or {}) if track else {}
    if sub is not None:
        overlay.source = "baseline_hub"
        overlay.origin.update(
            submission_id=sub.id,
            submission_name=sub.name,
            version=sub.version,
            supersedes_submission_id=sub.supersedes_id,
            notes=sub.notes or "",
            submitted_by=sub.created_by_name or "",
            # For the model-catalog export: where this config came from.
            catalog_tool="baseline-hub",
            page_path=f"/baseline-hub/{sub.id}",
        )
        name = sub.name
        overlay.label = f"{name} v{sub.version}" if (sub.version or 1) > 1 else name
        if not sub.engine_args:
            overlay.cards = board.measurement_cards(sub)
    if measurement is not None:
        bfcl_keys = {
            r.get("module") or r.get("module_name") for r in measurement.module_reports or []
            if isinstance(r, dict) and board.is_bfcl(r)
        }
        stale = bool(
            track
            and (
                board.benchmark_slug_differs(
                    measurement,
                    track.benchmark_slug,
                    track.benchmark_origins,
                )
                or board.stale_benchmark(
                    measurement,
                    track.benchmark_config_hash,
                    track.benchmark_config_hashes,
                    track.measurement_batch or 0,
                )
            )
        )
        if stale:
            # Results and board cells must use the stale scan's frozen bounds.
            floors = {k: v for k, v in floors.items() if k.partition(".")[0] not in bfcl_keys}
        else:
            rules = track.metric_rules if track else {}
            metric = (track.ranking_metric if track else None) or measurement.target_metric or ""
            overlay.evaluation = board.decision(measurement, metric, floors, rules)
        if overlay.evaluation and (
            bfcl_keys or any(r.get("measurement") for r in measurement.module_reports or [])
        ):
            measurement = board.rejudge_bfcl(
                measurement, floors, rules, verdict=overlay.evaluation,
            )
        if track:
            source = measurement.source or {}
            workspace = source.get("workspace") or {}
            if not isinstance(workspace, dict):
                workspace = {}
            reference = track.reference or {}
            evaluation = overlay.evaluation or {}
            # Keep evidence identities separate from mutable labels and operator notes.
            overlay.origin["track_evaluation"] = {
                "track_id": track.id,
                "workspace_id": workspace.get("id"),
                "tuning_revision": workspace.get("track_revision"),
                "start_config_id": workspace.get("start_config_id"),
                "measurement_revision": source.get("track_revision"),
                "measurement_id": measurement.id,
                "config_id": measurement.config_id,
                "scoring_revision": None if stale else track.current_revision_id,
                "stale_benchmark": stale,
                "evaluation_version": evaluation.get("version"),
                "reference_measurement_id": reference.get("measurement_id"),
                "reference_config_id": reference.get("config_id"),
                "points": {k: p["point_id"] for k, p in evaluation.get("selected", {}).items()},
            }
        if track and bfcl_keys:
            metric = track.ranking_metric or ""
            _, value, failure = board.ranking_for(
                measurement, ranking_metric=metric,
                ttft_percentile=Gate.from_dict(track.slo or {}).ttft_percentile,
                benchmark_slug=track.benchmark_slug,
                benchmark_config_hash=track.benchmark_config_hash,
                accepted_hashes=track.benchmark_config_hashes,
                origins=track.benchmark_origins,
                quality_floors=floors, metric_rules=None if stale else track.metric_rules,
                verdict=overlay.evaluation,
            )
            reason = failure.message if failure else ""
            if metric:
                overlay.ranking_value = value
            overlay.origin["bfcl_report_ranking"] = {
                "metric": metric, "value": value, "eligible": failure is None,
                "order": board.sort_key(value, {
                    "target_metric": metric,
                    "direction": track.metric_rules.get(metric, {}).get("direction"),
                })[1],
                "reason": "Benchmark version differs" if stale else reason,
                "reason_details": failure.details if failure else None,
                "stale_benchmark": stale,
                "gpu_count": measurement.gpu_count, "machine_count": measurement.machine_count,
                "columns": board.quality_of(
                    measurement.metrics or {}, measurement.module_reports or [],
                    track.board_columns, floors,
                ) if track.board_columns else [],
            }
        cfg = launch_config_of(measurement)
        port = int((sub.service_port if sub else 0) or run.service_port or 0)
        overlay.launch = cfg.model_copy(update={"service_port": port})
        if measurement.gpu_count:
            overlay.cards = board.measurement_cards(measurement)
        # Hub copied this from Run, so it is not a separate public Job description.
        if run.job_id is None:
            overlay.launch_command = measurement.launch_command or ""
        overlay.env_snapshot = dict(measurement.env_snapshot or {})
        overlay.machine_name = measurement.machine_name or ""
        overlay.module_reports = [
            r for r in (measurement.module_reports or []) if isinstance(r, dict)
        ] or None
        overlay.metrics = dict(measurement.metrics or {})
        overlay.verdict = {
            "passed": measurement.passed,
            "feasible": measurement.feasible,
            "score": measurement.score,
            "objective_value": measurement.objective_value,
        }
        overlay.ranking_metric = measurement.target_metric or ""
    elif sub is not None:
        overlay.launch = launch_config_of(sub)
        # Older measurement rows did not copy the weights path.
        if not overlay.launch.model_path and campaign is not None:
            overlay.launch = overlay.launch.model_copy(update={"model_path": campaign.model_path})
    benchmark: dict[str, Any] = {}
    slug = (measurement.benchmark_slug if measurement else "") or (
        sub.benchmark_slug if sub else ""
    )
    if slug:
        benchmark["slug"] = slug
    if measurement is not None:
        benchmark["config_hash_frozen"] = measurement.benchmark_config_hash or ""
        benchmark["submission_id"] = measurement.llmbench_submission_id or ""
        benchmark["dataset_build_id"] = measurement.dataset_build_id or ""
    if track is not None:
        if slug and slug == track.benchmark_slug:
            benchmark["config_hash_recorded"] = track.benchmark_config_hash or ""
            benchmark["benchmark_id"] = track.benchmark_id
            compatible = board.bfcl_accuracy_calibration_hashes(track)
            if len(compatible) > 1:
                benchmark["compatible_bfcl_config_hashes"] = sorted(compatible)
        overlay.platform = track_platform(track)
        overlay.gate = Gate.from_dict(track.slo) if track.slo else None
        overlay.quality_floors = floors
        overlay.metric_rules = track.metric_rules if not (measurement and stale) else {}
        if track.ranking_metric:
            overlay.ranking_metric = track.ranking_metric
        overlay.group = track_group(track)
    overlay.benchmark = {k: v for k, v in benchmark.items() if v not in (None, "")}
    return overlay


def run_id_for_submission(session: Session, submission_id: int) -> int | None:
    """The run a submission's numbers came from: its latest measurement's run,
    or — before it is measured — the latest run of its job (or, before jobs,
    of its hidden campaign)."""
    measurement = session.scalars(
        select(BaselineMeasurement)
        .where(BaselineMeasurement.submission_id == submission_id)
        .order_by(BaselineMeasurement.id.desc())
        .limit(1)
    ).first()
    if measurement is not None and measurement.run_id:
        return measurement.run_id
    submission = session.get(BaselineSubmission, submission_id)
    if submission is None or not (submission.job_id or submission.campaign_id):
        return None
    owner = (Run.job_id == submission.job_id) if submission.job_id else (
        Run.campaign_id == submission.campaign_id)
    run = session.scalars(select(Run).where(owner).order_by(Run.id.desc())).first()
    return run.id if run else None


def run_selector(session: Session, token: str) -> int | None:
    """Plugin hook: `submission:91` (or `s91`) is a Baseline Hub submission,
    resolved to the run its numbers came from."""
    if token.startswith("submission:") and token.split(":", 1)[1].isdigit():
        sub_id = int(token.split(":", 1)[1])
    elif token[:1] == "s" and token[1:].isdigit():
        sub_id = int(token[1:])
    else:
        return None
    run_id = run_id_for_submission(session, sub_id)
    if run_id is None:
        raise SelectorRefused(
            "submission_has_no_run", 409, "the submission has not been launched yet"
        )
    return run_id
