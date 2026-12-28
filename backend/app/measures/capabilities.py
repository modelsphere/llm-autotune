"""Read LLMBench catalogs without importing module code or interpreting raw results."""

from typing import Any

from llm_metric_schema import MetricCatalog, MetricRef, registry


def read_catalog(raw: dict[str, Any]) -> MetricCatalog:
    if not isinstance(raw, dict) or type(raw.get("version")) is not int:
        raise ValueError("missing metric catalog version")
    catalog = MetricCatalog.model_validate(raw)
    known = registry()
    for definition in catalog.definitions:
        # Preserve historical text and grouping. A familiar ID cannot silently
        # change units, type or interpretation. Unfamiliar definitions travel inline.
        public = known.get(definition.id)
        labels = {"name", "description", "category"}
        if public and public.model_dump(exclude=labels) != definition.model_dump(exclude=labels):
            raise ValueError(f"conflicting definition for {definition.id}")
    return catalog


def _check_modules(catalog: MetricCatalog, modules: list, *, preview: bool) -> None:
    if not isinstance(modules, list) or not all(isinstance(m, dict) for m in modules):
        raise ValueError("missing benchmark modules")
    if any(type(m.get("order_index")) is not int for m in modules):
        raise ValueError("missing module order")
    if not preview and any(type(m.get("id")) is not int for m in modules):
        raise ValueError("missing benchmark module ID")
    ordered = sorted(modules, key=lambda m: (m["order_index"], m.get("id", 0)))
    expected = [(m.get("module_name"), None if preview else m["id"]) for m in ordered]
    if [(i.module_name, i.benchmark_module_id) for i in catalog.instances] != expected:
        raise ValueError("metric catalog does not match benchmark modules")


def checked_metric_catalog(held: dict[str, Any]) -> dict[str, Any] | None:
    """Only absent catalogs are legacy. Keep the receipt with its immutable definitions."""
    raw, digest = held.get("metric_catalog"), held.get("metric_catalog_digest")
    if raw is None and digest is None:
        return None
    catalog = read_catalog(raw)
    seal = held.get("sealed_digest")
    if (type(held.get("id")) is not int or not isinstance(seal, str) or not seal
            or held.get("is_locked") is not True or catalog.digest() != digest):
        raise ValueError("invalid metric catalog receipt")
    _check_modules(catalog, held.get("modules"), preview=False)
    return {
        "benchmark_id": held["id"],
        "benchmark_digest": seal,
        "metric_catalog_digest": digest,
        "metric_catalog": catalog.model_dump(mode="json"),
    }


def checked_preview(response: dict, modules: list[dict]) -> dict:
    if not isinstance(response, dict):
        raise ValueError("missing metric preview")
    catalog = read_catalog(response.get("metric_catalog"))
    _check_modules(catalog, modules, preview=True)
    token = response.get("preview_digest")
    if (not isinstance(token, str) or len(token) != 64
            or any(c not in "0123456789abcdef" for c in token)):
        raise ValueError("invalid metric preview digest")
    return {"metric_catalog": catalog.model_dump(mode="json"), "preview_digest": token}


def metric_options(raw: dict, instance: str) -> dict | None:
    """A projection is not a catalog. Keep the original instance key, including '#2'."""
    catalog = read_catalog(raw)
    item = next((m for m in catalog.instances if m.instance == instance), None)
    if item is None:
        return None
    ids = {c.id for c in item.capabilities or []}
    return {
        **item.model_dump(mode="json"),
        "definitions": [d.model_dump(mode="json") for d in catalog.definitions if d.id in ids],
    }


def metric_ref_problem(raw: dict, ref: dict) -> dict | None:
    catalog = read_catalog(raw)
    parsed = MetricRef.model_validate(ref)
    try:
        catalog.resolve(parsed)
    except ValueError as exc:
        return {
            "path": f"/{exc}",
            "message": f"{parsed.instance}.{parsed.id} does not support this {exc}",
            "ref": parsed.model_dump(mode="json"),
        }
    return None
