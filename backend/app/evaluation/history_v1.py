"""Frozen Alembic data codec for pre-manifest records. Never import current judge code."""

import math
import re

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


def convert_history(module, raw, params):
    family = module.split("#")[0]
    guide = family in ("perf_guidellm", "perf_guidellm_sweep")
    points, unknown = {}, set()
    reported = raw.get("reported_concurrency")
    auto = guide and (params.get("search_mode") == "auto" or "search_probes" in raw)
    fields = {}
    for k, v in raw.items():
        if isinstance(v, dict) and re.fullmatch(r"c\d+", k):
            for leaf, n in v.items():
                fields[k + "." + leaf] = n
        else:
            fields[k] = v
    for key, value in fields.items():
        match = re.fullmatch(r"c(\d+)\.(.+)", key)
        name = match[2] if match else key
        level = int(match[1]) if match else None
        ref, factor = {}, 1
        stat = re.fullmatch(r"(ttft|first_token|tpot|itl)_(mean|p50|p90|p99)_ms", name)
        if not (type(value) in (int, float) and math.isfinite(value)):
            unknown.add(key)
            continue
        if family == "bfcl_v4" and name == "valid" and level is not None:
            points.setdefault(level, {"readings": []})["valid"] = value == 1
            continue
        if family == "bfcl_v4" and (name == "accuracy" or name.startswith("accuracy_")):
            ref["id"] = "accuracy"
            if name != "accuracy":
                ref["dimensions"] = {"task": name[9:]}
        elif (family == "bfcl_v4" or guide) and name in ("input_tpm", "output_tpm", "total_tpm"):
            ref["id"] = name[:-4] + "_token_rate"
            factor = 1 / 60
        elif guide and name in ("input_tps_mean", "output_tps_mean", "total_tps_mean"):
            ref["id"] = name[:-9] + "_token_rate"
        elif guide and name == "request_output_tps":
            ref["id"] = "output_token_rate_per_slot"
        elif family == "replay" and name == "uptime":
            ref["id"] = "success_rate"
        elif family == "replay" and name == "equivalent_tpm" and params.get("schedule") == "timed":
            ref["id"] = "equivalent_token_rate"
            factor = 1 / 60
        elif family == "replay" and name == "output_tps_mean":
            ref = {"id": "request_output_token_rate", "stat": "mean"}
        elif stat and (guide or family in ("replay", "bfcl_v4")):
            series = stat[1]
            if family == "bfcl_v4":
                series = {"ttft": "bfcl.answer_ttft", "first_token": "ttft"}.get(series)
            elif guide:
                series = {"ttft": "ttft", "tpot": "guidellm.tpot", "itl": "guidellm.itl"}.get(
                    series
                )
            elif series != "ttft":
                series = None
            if series:
                ref = {"id": series, "stat": stat[2]}
        elif family == "opencompass" and name in (params.get("selected_benchmarks") or []):
            # Legacy keys don't establish the number of repeated draws.
            if type(params.get("avg_k")) is int and 0 <= value <= 1:
                ref = {
                    "id": "opencompass.avg_at_k",
                    "dimensions": {"task": name, "k": params["avg_k"]},
                }
        if not ref:
            unknown.add(key)
            continue
        point = points.setdefault(level, {"readings": []})
        point["readings"].append({**ref, "value": value * factor, "source": key})
    result = []
    for level, point in points.items():
        if level is None and len(points) > 1:
            # Raw representative is retained on the row, never assigned to a level.
            unknown.update(r["source"] for r in point["readings"])
            continue
        result.append(
            {
                "concurrency": level
                if level is not None
                else (None if auto else params.get("concurrency")),
                **point,
            }
        )
    return {
        "format": 1,
        "instance": module,
        "points": result,
        "unmapped": sorted(unknown),
        "reported_concurrency": reported,
        "confirmation": "unknown" if auto else None,
        "historical": True,
    }


def local_history(metrics, reports):
    grouped = {}
    for key, v in (metrics or {}).items():
        name, sep, field = key.partition(".")
        if sep:
            grouped.setdefault(name, {})[field] = v
    params = {
        r.get("module") or r.get("module_name"): r.get("params") or {}
        for r in reports or []
        if isinstance(r, dict)
    }
    return {k: convert_history(k, fields, params.get(k, {})) for k, fields in grouped.items()}


def backfill(op, table_name):
    db = op.get_bind()
    if "historical_evidence" not in {c["name"] for c in sa.inspect(db).get_columns(table_name)}:
        op.add_column(
            table_name,
            sa.Column(
                "historical_evidence", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=True
            ),
        )
    table = sa.Table(table_name, sa.MetaData(), autoload_with=db)
    c = table.c
    q = sa.select(c.id).where(c.historical_evidence.is_(None))
    if table_name == "results":
        q = q.add_columns(c.metrics, c.raw).where(c.source == "llmbench")
    elif table_name == "baseline_measurements":
        q = q.add_columns(c.metrics, c.module_reports, c.config_id, c.run_id, c.submission_id)
    elif table_name == "arena_runs":
        q = q.add_columns(c.metrics, c.evidence)
    last = 0
    while rows := db.execute(q.where(c.id > last).order_by(c.id).limit(250)).mappings().all():
        for row in rows:
            last = row["id"]
            if not row["metrics"] or not isinstance(row["metrics"], dict):
                continue
            raw = row.get("raw") or {}
            reports = row.get("module_reports") or (row.get("evidence") or {}).get("reports")
            if raw.get("measurement_manifest") or any(
                isinstance(r, dict) and r.get("measurement") for r in reports or []
            ):
                continue
            data = {"format": 1, "instances": local_history(row["metrics"], reports)}
            if table_name == "baseline_measurements":
                data["origin"] = {k: row[k] for k in ("config_id", "run_id", "submission_id")}
                data["origin"]["config_status"] = "unverified"
            db.execute(table.update().where(c.id == last).values(historical_evidence=data))
