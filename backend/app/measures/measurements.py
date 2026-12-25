"""Read one LLMBench attempt without flattening its module names, points or dimensions."""

import hashlib
import json
from typing import Any

from llm_metric_schema import ModuleMeasurement, RunBinding

from app.measures.capabilities import read_catalog


def read_measurements(raw: dict[str, Any]) -> dict[str, ModuleMeasurement]:
    """Only the pre-protocol shape can lack a manifest. Never infer evidence from flat keys."""
    manifest = raw.get("measurement_manifest")
    digest = raw.get("measurement_digest")
    runs = raw.get("runs", [])
    only = raw.get("measurement_only", False)
    if type(only) is not bool:
        raise ValueError("invalid measurement mode")
    if manifest is None and digest is None:
        if only:
            raise ValueError("measurement-only execution without a manifest")
        if raw.get("attempt") is not None or any(
            isinstance(r, dict) and r.get("measurement") is not None for r in (runs or [])
        ):
            raise ValueError("measurement without manifest")
        return {}
    if (
        not isinstance(manifest, dict)
        or manifest.get("measurement_only", False) is not only
        or type(manifest.get("version")) is not int
        or manifest["version"] not in (1, 2)
    ):
        raise ValueError("unsupported measurement manifest")
    data = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if hashlib.sha256(data.encode()).hexdigest() != digest:
        raise ValueError("measurement digest mismatch")
    attempt = raw.get("attempt")
    if (
        type(attempt) is not int
        or attempt < 1
        or type(raw.get("run_attempts")) is not int
        or attempt != raw["run_attempts"]
    ):
        raise ValueError("inconsistent measurement attempt")

    if only and (
        raw.get("passed") is not None or raw.get("score_total") is not None or raw.get("error")
    ):
        raise ValueError("measurement-only submission contains a verdict or error")
    if raw.get("status") != "done" or (not only and type(raw.get("passed")) is not bool):
        raise ValueError("incomplete measurement submission")
    catalog = read_catalog(manifest.get("catalog"))
    bindings = manifest.get("bindings")
    if (
        not isinstance(runs, list)
        or not isinstance(bindings, list)
        or len(runs) != len(catalog.instances)
    ):
        raise ValueError("missing measurement runs")
    pending = {}
    for run in runs:
        if not isinstance(run, dict) or type(run.get("id")) is not int or run["id"] in pending:
            raise ValueError("invalid or duplicate run ID")
        pending[run["id"]] = run
    evidence = {}
    for instance, raw_binding in zip(catalog.instances, bindings, strict=True):
        binding = RunBinding.model_validate(raw_binding)
        binding.check_instance(instance)
        if manifest["version"] == 1 and (binding.grid or binding.auto_max_concurrency):
            raise ValueError("multiple points require manifest version 2")
        run = pending.pop(binding.run_id, None)
        if (
            run is None
            or run.get("module_name") != instance.module_name
            or type(run.get("benchmark_module_id")) is not int
            or run["benchmark_module_id"] != instance.benchmark_module_id
            or run.get("instance") != instance.instance
        ):
            raise ValueError("wrong measurement instance")
        measured = run.get("measurement")
        status = run.get("status")
        if only and (
            not binding.enabled
            or status != "done"
            or run.get("error")
            or run.get("passed") is not None
            or run.get("score") is not None
            or run.get("native_report") is not None
            or run.get("metric_configs_json")
        ):
            raise ValueError("invalid measurement-only run")
        if status not in ("done", "failed", "skipped"):
            raise ValueError("unfinished measurement run")
        if status != "done" and raw.get("passed") is True:
            raise ValueError("successful submission contains an unsuccessful run")
        report = run.get("native_report")
        diagnostics = run.get("point_diagnostics")
        if not binding.enabled:
            if measured is not None or report is not None or diagnostics is not None:
                raise ValueError("unbound measurement")
            continue
        if measured is None and status != "done" and report is None and diagnostics is None:
            continue
        if status == "skipped":
            raise ValueError("unexpected measurement for skipped run")
        m = binding.read(measured, catalog, instance, completed=status == "done")
        if report is not None and (
            not isinstance(report, dict)
            or type(report.get("reported_point_id")) is not int
            or report["reported_point_id"]
            not in {p.id for p in m.points if p.status == "completed"}
        ):
            raise ValueError("invalid native report point")
        if diagnostics is not None and (
            not isinstance(diagnostics, dict)
            or not diagnostics.keys() <= {str(p.id) for p in m.points}
        ):
            raise ValueError("orphan point diagnostics")
        evidence[instance.instance] = m
    return evidence
