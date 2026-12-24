"""Benchmarks (S4): compile any form, create it on LLMBench and lock it.

A benchmark is LLMBench's; its id here is its slug and its `benchmark_hash`
is LLMBench's own config hash (app/ledger/benchmarks.py).
"""

from __future__ import annotations

from typing import Any

import anyio
import yaml
from fastapi import APIRouter, Body, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1 import ApiError
from app.core.auth import Principal, get_principal
from app.db.base import get_async_session
from app.db.models import Workspace
from app.evaluation.benchmark_pin import reference
from app.evaluation.benchmark_spec import QUALITY_MODULE, SWEEP_MODULE, replay_module
from app.evaluation.benchmarks import BenchmarkRefused, ensure_document
from app.evaluation.llmbench import LLMBenchClient
from app.ledger import benchmarks as forms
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


def _out(held: dict[str, Any], client: LLMBenchClient, compiled: forms.Compiled | None = None):
    doc = {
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
    return {
        **reference(held),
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


def lock(body: dict[str, Any], client: LLMBenchClient | None = None) -> dict[str, Any]:
    """Compile a benchmark in any form, create it on LLMBench and lock it.
    Blocking; ApiError says why not."""
    client = client or LLMBenchClient()
    try:
        compiled = forms.compile_benchmark(body, client)
    except ValueError as exc:  # the spec's own validation
        raise ApiError(422, "invalid", str(exc)) from exc
    if compiled.problems:
        raise ApiError(422, "invalid", "the benchmark is not valid", compiled.problems)
    slug = str(compiled.doc["slug"])
    try:
        ensure_document(client, compiled.doc, slug)
    except (BenchmarkRefused, ValueError) as exc:
        raise ApiError(409, "conflict", str(exc)) from exc
    held = client.get_benchmark(slug) or {}
    drift = forms.differences(compiled.doc, held)
    if drift:
        raise ApiError(
            409, "conflict",
            f"LLMBench already holds another benchmark as {slug}",
            [{"path": "", "message": d} for d in drift],
        )
    if not held.get("sealed_digest"):
        sealed = client.seal_benchmark(held["id"], held["config_hash"])
        if (not sealed.get("sealed_digest") or sealed.get("id") != held["id"]
                or sealed.get("config_hash") != held["config_hash"]):
            raise ApiError(409, "conflict", "LLMBench did not seal the requested benchmark")
        held = sealed
    return _out(held, client, compiled)


@router.post("", summary="S4: compile a benchmark and lock it")
async def create_benchmark(
    body: dict[str, Any] = Body(...),
    _: Principal = Depends(get_principal),
):
    return await anyio.to_thread.run_sync(lambda: lock(body))


@router.get("/{slug}", summary="A benchmark, in every form")
async def get_benchmark(slug: str, principal: Principal = Depends(get_principal),
                        db: AsyncSession = Depends(get_async_session)):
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


    def _read() -> dict[str, Any]:
        client = LLMBenchClient()
        held = client.get_benchmark(slug)
        if held is None:
            raise ApiError(404, "not_found", f"LLMBench has no benchmark {slug}")
        result = _out(held, client)
        if principal.managed:
            return {k: result[k] for k in ("id", "status", "benchmark_hash", "modules")}
        return result

    return await anyio.to_thread.run_sync(_read)
