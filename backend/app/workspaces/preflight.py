"""The same workspace checks for preview, launch, measurement and final checks."""

from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy.orm import Session

from app.control.engines import rules, vocabulary
from app.control.engines.env_keys import placement_env
from app.control.recipe import Recipe
from app.control.recipe.check import recipe_problems
from app.control.recipe.convert import diff
from app.control.recipe.legacy import split_image
from app.control.recipe.render import chart_commands
from app.control.recipe.shape import shape
from app.core.auth import managed_evaluation
from app.db.models import ConfigRecord, Workspace
from app.hardware import normalize_gpu_type
from app.workspaces import core, engines, insights

_JSON = {"additional_config", "compilation_config", "speculative_config", "cuda_graph_config"}


def _object(pairs: list[tuple[str, Any]]) -> dict:
    data = {}
    for k, v in pairs:
        if k in data:
            raise ValueError(f"duplicate key {k!r}")
        data[k] = v
    return data


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _leaves(value: Any, key: str) -> dict:
    if not isinstance(value, dict) or not value:
        return {key: value}
    return {name: leaf for k, v in value.items() for name, leaf in _leaves(v, f"{key}.{k}").items()}


def _settings(recipe: Recipe) -> dict:
    out = {}
    for key, value in recipe.flags().items():
        if key in _JSON:
            if (
                key == "compilation_config"
                and isinstance(value, int)
                and not isinstance(value, bool)
            ):
                out[key] = value
                continue
            try:
                obj = json.loads(
                    str(value), object_pairs_hook=_object, parse_constant=_invalid_constant
                )
                if not isinstance(obj, dict):
                    raise ValueError("expected an object")
                out.update(_leaves(obj, key))
            except (ValueError, RecursionError) as exc:
                raise core.WorkspaceRefused(
                    f"invalid {key}", [{"path": f"/config/{key}", "message": str(exc)}]
                ) from exc
        else:
            out[key] = value
    return out


def _site(recipe: Recipe) -> dict:
    # Match the deployment envelope against an authorized base even for a
    # config supplied as a document, hash or previously recorded id.
    values = {k: v for k, v in recipe.values.items() if k not in {"extraArgs", "env", "image"}}
    image = recipe.values.get("image") or {}
    values["image"] = {k: v for k, v in image.items() if k not in {"tag", "repository"}}
    return {"values": values, "inputs": recipe.inputs, "chart": recipe.chart}


# Only bounded, single-token numeric options. All other launch inputs are inherited
# as a unit from one approved base (including file contents and image digest).
_TUNABLE = {
    "sglang": {
        "mem-fraction-static": (0.05, 0.99),
        "chunked-prefill-size": (1, 1048576),
        "max-running-requests": (1, 65536),
        "max-prefill-tokens": (1, 1048576),
        "schedule-conservativeness": (0.01, 10.0),
        "cuda-graph-max-bs": (1, 65536),
    },
    "vllm": {
        "gpu-memory-utilization": (0.05, 0.99),
        "max-num-seqs": (1, 65536),
        "max-num-batched-tokens": (1, 1048576),
    },
}


def _locked_inputs(config: ConfigRecord) -> str:
    recipe = dict(config.recipe)
    values = dict(recipe["values"])
    args = values.pop("extraArgs", [])
    if not isinstance(args, list) or not all(isinstance(v, str) for v in args):
        raise core.WorkspaceRefused("invalid engine arguments")
    fixed = []
    seen = set()
    tunable = _TUNABLE.get(recipe["engine"], {})
    for arg in args:
        key, _, raw = arg.partition("=")
        name = key.removeprefix("--")
        if not key.startswith("--") or name not in tunable:
            fixed.append(arg)
            continue
        lo, hi = tunable[name]
        pattern = r"[0-9]{1,8}" if isinstance(lo, int) else r"[0-9]{1,2}(?:\.[0-9]{1,10})?"
        if name in seen or not re.fullmatch(pattern, raw) or not lo <= float(raw) <= hi:
            raise core.WorkspaceRefused(f"invalid or duplicate tuning option {name}")
        seen.add(name)
    recipe["values"] = {**values, "extraArgs": fixed}
    return json.dumps([recipe, config.files or {}], sort_keys=True, allow_nan=False)


def _managed_config(session: Session, ws: Workspace, config: ConfigRecord) -> None:
    for key in [ws.search["start"], *(ws.search.get("bases") or [])]:
        base = session.get(ConfigRecord, int(key))
        if base and base.id == config.id:
            return
        if base and _locked_inputs(config) == _locked_inputs(base):
            return
    raise core.WorkspaceRefused("managed evaluation only accepts approved numeric tuning options",
                                code="lever_not_allowed")


def validate(session: Session, ws: Workspace, config: ConfigRecord, *, final: bool = False) -> dict:
    try:
        if managed_evaluation(ws):
            _managed_config(session, ws, config)
        core.one_pod(config)
        core.check_levers(session, ws, config)
        if not final:
            core.check_candidate_limit(session, ws, config)
    except (TypeError, AttributeError, KeyError) as exc:
        raise core.WorkspaceRefused("malformed recipe values") from exc
    hw = engines.hardware(session, ws)
    if hw["vendor"] != "ascend" and not any(t.startswith("ASCEND-") for t in hw["allocated_types"]):
        return {}
    recipe = Recipe.model_validate(config.recipe)
    problems: list[dict] = []

    def reject(key: str, message: str):
        problems.append({"path": f"/config/{key}", "message": message})

    card = hw["card_type"]
    if any(t not in ("unknown", card) for t in hw["allocated_types"]):
        reject("card_type", "allocated card type differs from the target")
    if config.gpu_type and normalize_gpu_type(config.gpu_type) not in ("", card):
        reject("card_type", "the config is for another card type")
    if (recipe.engine, recipe.image) not in core.engine_images(session, ws):
        reject("image", "no authorized base for this engine and image")
    if recipe.engine not in {"sglang", "vllm"} or recipe.topology != "single-node":
        reject("engine", "Ascend workspaces require single-node vLLM or SGLang")
    for problem in recipe_problems(recipe):
        reject(problem["param"] or "values", problem["message"])
    world = shape(recipe).total_gpus
    if not 0 < world <= int(ws.grant.get("cards_per_node") or 0):
        reject("cards", "the pod does not fit on a granted machine")

    bases = [
        session.get(ConfigRecord, int(key))
        for key in [ws.search["start"], *ws.search.get("bases", [])]
    ]
    possible = [Recipe.model_validate(row.recipe) for row in bases if row.engine == recipe.engine]
    compatible = [b for b in possible if _site(b) == _site(recipe)]
    if not compatible:
        reject("values", "site, model and resource fields must match an authorized base")
    if problems:
        raise core.WorkspaceRefused("invalid Ascend configuration", problems)
    base = min(compatible, key=lambda b: (b.image != recipe.image, len(diff(b, recipe))))
    prior, current = _settings(base), _settings(recipe)
    for key in ("tp", "dp", "pp"):
        if key in current and (type(current[key]) is not int or current[key] < 1):
            reject(key, "parallelism must be a positive whole number")
    if not problems and recipe.engine == "sglang" and current.get("enable_dp_attention"):
        if current.get("tp", 1) % current.get("dp", 1):
            reject("dp", "DP attention needs dp to divide tp")
    old_env = base.env()
    seen = set()
    for entry in recipe.values.get("env") or []:
        key = entry.get("name", "") if isinstance(entry, dict) else ""
        if not isinstance(key, str) or not re.fullmatch("[A-Z_][A-Z_0-9]*", key) or key in seen:
            reject("env", "invalid or duplicate environment variable")
            continue
        seen.add(key)
        if placement_env(key):
            reject(f"env.{key}", "device, rank, network or credential is site-managed")
        if set(entry) != {"name", "value"} and entry not in (base.values.get("env") or []):
            reject(f"env.{key}", "a tuning change cannot introduce a value source")
    prior.update({f"env.{k}": v for k, v in old_env.items()})
    current.update({f"env.{k}": v for k, v in recipe.env().items()})
    changed = sorted(
        k
        for k in prior.keys() | current.keys()
        if k not in prior or k not in current or prior[k] != current[k]
    )
    for key in changed:
        if key.startswith(
            ("env.HCCL_", "env.ASCEND_", "env.RANK_", "env.PYTORCH_NPU_", "env.DEEPEP_HCCL_")
        ):
            reject(key, "keep the approved Ascend runtime settings of the base")
        precision = insights.rule_direction(key) == "precision" or key.endswith(".dtype")
        if precision and not core._lever(ws, "precision"):
            reject(key, "this workspace keeps precision fixed")
        if not precision and any(fnmatchcase(key, p) for p in rules.default_forbidden()):
            reject(key, "this change would alter the target")
    allowed = (ws.search["levers"].get("files") or {}).get("paths") or []
    for name in (config.files or {}).keys() | (bases[0].files or {}).keys():
        if (config.files or {}).get(name) == (bases[0].files or {}).get(name):
            continue
        path = PurePosixPath(name)
        if (
            not path.is_absolute()
            or ".." in path.parts
            or str(path) != name
            or (allowed and not any(path.is_relative_to(p) for p in allowed))
        ):
            reject("files", "file outside the workspace's permitted directories")

    row = engines.image_row(session, recipe, "ascend")
    warnings, unchecked = [], ["NPU initialization", "operator support", "runtime defaults"]
    pinned = split_image(recipe.image)[2]
    verified = row and row.status == "ok" and row.image_digest and pinned and not config.files
    if not verified:
        unchecked.append("parser for this exact digest")
    if row and row.status != "failed":
        vocab = vocabulary.from_row(row)
        flags = recipe.flags()
        findings = vocabulary.unknown_flag_problems(flags, vocab, recipe.engine)
        findings += vocabulary.bad_choice_problems(flags, vocab, recipe.engine)
        for issue in findings:
            if verified:
                reject(issue["param"], issue["message"])
            else:
                warnings.append(issue["message"])
    if config.files:
        unchecked.append("mounted file effects")
    for key in changed:
        if key not in current and key.partition(".")[0] in _JSON:
            warnings.append(f"{key} removed from the base")
    if problems:
        raise core.WorkspaceRefused("invalid Ascend configuration", problems)
    return {
        "not_checked": unchecked,
        "warnings": warnings,
        "effective_diff": {k: {"before": prior.get(k), "after": current.get(k)} for k in changed},
        "vocabulary": row.status if row else "missing",
        "commands": chart_commands(recipe),
    }
