"""Benchmarks (S4): compile any form, create it on LLMBench and lock it.

A benchmark is LLMBench's; its id here is its slug and its `benchmark_hash`
is LLMBench's own config hash (app/ledger/benchmarks.py).
"""

from __future__ import annotations

from typing import Any

import anyio
import httpx
import yaml
from fastapi import APIRouter, Body, Depends
from llm_metric_schema import MetricRef
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ApiError
from app.core.auth import Principal, get_principal
from app.db.base import get_async_session
from app.db.models import Workspace
from app.evaluation.base import EvaluatorRejected
from app.evaluation.benchmark_pin import reference
from app.evaluation.benchmark_spec import QUALITY_MODULE, SWEEP_MODULE, replay_module
from app.evaluation.benchmarks import BenchmarkRefused, ensure_document
from app.evaluation.llmbench import LLMBenchClient
from app.evaluation.track_rules import unknown_target_metrics
from app.ledger import benchmarks as forms
from app.measures.capabilities import (
    checked_metric_catalog,
    checked_preview,
    metric_options,
    metric_ref_problem,
)
from app.workspaces import core

router = APIRouter(prefix="/benchmarks", tags=["Setup"])


def _kind(module_name: str) -> str:
    if module_name == SWEEP_MODULE:
        return "sweep"
    if module_name == replay_module():
        return "replay"
    if module_name == QUALITY_MODULE:
        return "quality"
    return "other"


def _receipt(held: dict) -> dict | None:
    try:
        return checked_metric_catalog(held)
    except ValueError as exc:
        raise ApiError(502, "invalid_catalog", "Invalid LLMBench metric catalog") from exc


def check_target_thresholds(body: dict) -> None:
    """Check manual target writes before normalization discards Campaign offsets."""
    objective = body.get("objective")
    nested = objective.get("redlines") if isinstance(objective, dict) else None
    for path, rows, correction in (
        ("redlines", body.get("redlines"), "an absolute minimum or maximum in redlines[].value"),
        ("objective/redlines", nested, "an absolute limit in top-level redlines[].value"),
        ("quality", body.get("quality"), "an absolute minimum in quality[].floor"),
    ):
        if not isinstance(rows, list):
            continue
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            for key in ("relative_to", "factor"):
                if row.get(key) is not None:
                    message = f"Targets do not support relative thresholds. Set {correction}."
                    raise ApiError(422, "invalid", message,
                                   [{"path": f"/{path}/{i}/{key}", "message": message}])


def check_target_metrics(held: dict | None, doc: dict, *, saved: bool = False) -> None:
    """Use the already fetched receipt, never the native grading configuration."""
    if not held or held.get("measurement_only") is not True or not held.get("sealed_digest"):
        return
    receipt = _receipt(held)
    if not receipt:
        return
    unknown = unknown_target_metrics(receipt["metric_catalog"], held["modules"], doc)
    if unknown:
        problems = [{
            "path": "/target/revision" if saved else path,
            "message": f"{path}: this benchmark does not report {key!r}",
        } for path, key in unknown]
        raise ApiError(422, "invalid", problems[0]["message"], problems)


def _out(held: dict[str, Any], client: LLMBenchClient, compiled: forms.Compiled | None = None):
    doc = {
        **({"measurement_only": True} if held.get("measurement_only") else {}),
        "slug": held.get("slug"),
        "version": held.get("version"),
        "modules": [
            {"module_name": m.get("module_name"), "params": m.get("params_json") or {},
             "metric_configs": m.get("metric_configs", m.get("metric_configs_json")) or [],
             "weight": float(m.get("weight") or 0), "order_index": m.get("order_index", i),
             "skip_if_prev_failed": bool(m.get("skip_if_prev_failed", False))}
            for i, m in enumerate(held.get("modules") or [])
        ],
    }
    keys = forms.module_keys(doc)
    catalog = _receipt(held)
    return {
        **reference(held),
        **(catalog or {"metric_catalog": None, "metric_catalog_digest": None}),
        "status": "locked" if held.get("is_locked") else "unlocked",
        "spec": compiled.spec if compiled is not None else forms.to_spec(doc, client),
        "params": compiled.params if compiled is not None else {},
        "llmbench_yaml": yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        "modules": [
            {"key": key, "kind": _kind(str(m["module_name"]))}
            for key, m in zip(keys, sorted(doc["modules"], key=lambda m: m["order_index"]),
                              strict=True)
        ],
    }


def lock(
    body: dict[str, Any], client: LLMBenchClient | None = None, *,
    preview_digest: str | None = None, workspace_measurement: bool = False,
) -> dict[str, Any]:
    """Compile a benchmark in any form, create it on LLMBench and lock it.
    Blocking; ApiError says why not."""
    client = client or LLMBenchClient()
    try:
        compiled = forms.compile_benchmark(
            body, client, workspace_measurement=workspace_measurement,
        )
    except ValueError as exc:  # the spec's own validation
        raise ApiError(422, "invalid", str(exc)) from exc
    if compiled.problems:
        raise ApiError(422, "invalid", "the benchmark is not valid", compiled.problems)
    slug = str(compiled.doc["slug"])
    try:
        if compiled.doc.get("measurement_only"):
            modules = [
                {
                    "module_name": m["module_name"], "params_json": m.get("params", {}),
                    "order_index": m.get("order_index", i), "weight": m.get("weight", 0),
                    "metric_configs": m.get("metric_configs", []),
                    "skip_if_prev_failed": m.get("skip_if_prev_failed", False),
                }
                for i, m in enumerate(compiled.doc["modules"])
            ]
            preview = checked_preview(
                client.preview_metrics(modules, measurement_only=True), modules,
            )
            if preview_digest is not None and preview_digest != preview["preview_digest"]:
                raise ApiError(409, "conflict", "Benchmark changed. Preview it again.")
            preview_digest = preview["preview_digest"]
        ensure_document(client, compiled.doc, slug)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 422):
            raise ApiError(422, "invalid", "Invalid benchmark modules") from exc
        raise ApiError(502, "preview_failed", "LLMBench refused the benchmark") from exc
    except (BenchmarkRefused, EvaluatorRejected, ValueError) as exc:
        raise ApiError(409, "conflict", str(exc)) from exc
    held = client.get_benchmark(slug) or {}
    drift = forms.differences(compiled.doc, held)
    if drift:
        raise ApiError(
            409, "conflict",
            f"LLMBench already holds another benchmark as {slug}",
            [{"path": "", "message": d} for d in drift],
        )
    if not held.get("sealed_digest") or preview_digest is not None:
        kwargs = {"preview_digest": preview_digest} if preview_digest is not None else {}
        try:
            sealed = client.seal_benchmark(held["id"], held["config_hash"], **kwargs)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                raise ApiError(409, "conflict", "Benchmark changed. Preview it again.") from exc
            raise
        if preview_digest is not None and not sealed.get("metric_catalog"):
            raise ApiError(409, "conflict", "LLMBench did not confirm the metric preview")
        if (not sealed.get("sealed_digest") or sealed.get("id") != held["id"]
                or sealed.get("measurement_only", False) is not held.get("measurement_only", False)
                or sealed.get("config_hash") != held["config_hash"]):
            raise ApiError(409, "conflict", "LLMBench did not seal the requested benchmark")
        # The admin seal response may contain unmasked judge credentials. Keep
        # the public module data, checking the catalog against those exact rows.
        for key in ("sealed_digest", "is_locked", "metric_catalog", "metric_catalog_digest"):
            if key in sealed:
                held[key] = sealed[key]
    return _out(held, client, compiled)


@router.post("", summary="S4: compile a benchmark and lock it")
async def create_benchmark(
    body: dict[str, Any] = Body(...),
    preview_digest: str | None = None,
    _: Principal = Depends(get_principal),
):
    return await anyio.to_thread.run_sync(lambda: lock(body, preview_digest=preview_digest))


class PreviewModule(BaseModel):
    module_name: str
    params_json: dict[str, Any]
    order_index: int = Field(ge=0)
    metric_configs: list[dict] = Field(default_factory=list)
    weight: float = Field(default=0, ge=0, le=1)
    skip_if_prev_failed: bool = Field(default=False, exclude_if=lambda v: not v)


class PreviewRequest(BaseModel):
    measurement_only: StrictBool = False
    modules: list[PreviewModule] = Field(min_length=1)


@router.post("/metric-preview")
def preview_metrics(body: PreviewRequest, principal: Principal = Depends(get_principal)):
    if principal.managed:
        raise ApiError(403, "forbidden", "Managed agents cannot preview benchmark drafts")
    modules = body.model_dump()["modules"]
    try:
        response = LLMBenchClient().preview_metrics(modules, measurement_only=body.measurement_only)
        return {**checked_preview(response, modules), "measurement_only": body.measurement_only}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (400, 422):
            raise ApiError(422, "invalid", "Invalid benchmark modules") from exc
        raise ApiError(502, "preview_failed", "LLMBench could not preview this draft") from exc
    except (httpx.HTTPError, ValueError, EvaluatorRejected) as exc:
        raise ApiError(502, "preview_failed", "Cannot read LLMBench metric preview") from exc


async def _allow_read(
    slug: str, principal: Principal = Depends(get_principal),
    db: AsyncSession = Depends(get_async_session),
) -> Principal:
    if principal.is_agent:
        ws = await db.get(Workspace, principal.workspace_id)
        if not ws:
            raise ApiError(404, "not_found", "unknown workspace")
        if ws.isolated:
            doc = await db.run_sync(core.target_document, ws)
            allowed = [doc.get("benchmark"), doc.get("final_benchmark"),
                       *(ws.search.get("benchmarks") or {}).values()]
            if slug not in {b.get("id") for b in allowed if isinstance(b, dict)}:
                raise ApiError(404, "not_found", "unknown workspace benchmark")
    return principal


def _get(client: LLMBenchClient, slug: str) -> dict:
    held = client.get_benchmark(slug)
    if held is None:
        raise ApiError(404, "not_found", f"LLMBench has no benchmark {slug}")
    return held


@router.get("/{slug}", summary="A benchmark, in every form")
def get_benchmark(slug: str, principal: Principal = Depends(_allow_read)):
    client = LLMBenchClient()
    result = _out(_get(client, slug), client)
    if principal.managed:
        return {k: result[k] for k in ("id", "status", "benchmark_hash", "modules")}
    return result


def _catalog(slug: str, principal: Principal = Depends(_allow_read)) -> dict:
    # No spec compilation or live module lookups for historical catalog reads.
    receipt = None if principal.managed else _receipt(_get(LLMBenchClient(), slug))
    if receipt is None:
        raise ApiError(404, "no_catalog", "No sealed metric catalog available")
    return receipt["metric_catalog"]


@router.get("/{slug}/metrics")
def instance_metrics(instance: str, catalog: dict = Depends(_catalog)):
    options = metric_options(catalog, instance)
    if options is None:
        raise ApiError(404, "not_found", "Unknown module instance")
    return options


@router.post("/{slug}/metrics/validate")
def validate_metric(ref: MetricRef, catalog: dict = Depends(_catalog)):
    problem = metric_ref_problem(catalog, ref.model_dump())
    if problem:
        raise ApiError(422, "invalid", "Unsupported metric reference", [problem])
    return ref
