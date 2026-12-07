"""A config from a live production replica (plan P4, S1: `{"live": {endpoint}}`).

The replica says what it runs: SGLang publishes its server arguments
(`/get_server_info`, or `/server_info` on newer releases). The arguments
that differ from the engine's defaults are the config; the defaults come
from the image's flag list the platform recorded (the engine vocabulary), so
an argument left at its default is not written into the config. The image
is the one named, else the recorded image whose engine version matches the
replica's. Arguments about where the server listens or how it is reached are
dropped and listed.

vLLM publishes no arguments: importing from one is refused with a pointer
to the recipe or command it was started with.
"""

from __future__ import annotations

import shlex
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.recipe.campaign import with_image
from app.control.recipe.importer import parse
from app.db.models import EngineVocabulary
from app.ledger import configs as ledger
from app.workspaces import discovery
from app.workspaces.insights import normal_flag

# Where the server listens, how it is reached and what it logs: not part of
# how it serves, so not part of a config.
_PLACEMENT = {
    "host", "port", "api_key", "admin_api_key", "served_model_name", "model_path",
    "tokenizer_path", "log_level", "log_level_http", "log_requests", "log_requests_level",
    "show_time_cost", "enable_metrics", "decode_log_interval", "file_storage_path",
    "nccl_init_addr", "dist_init_addr", "node_rank", "nnodes", "random_seed",
    "crash_dump_folder", "prometheus_multiproc_dir", "bucket_time_to_first_token",
    "bucket_inter_token_latency", "bucket_e2e_request_latency", "collect_tokens_histogram",
    "kv_events_config", "enable_request_time_stats_logging", "warmups", "base_gpu_id",
    "gpu_id_step", "device", "skip_server_warmup", "download_dir", "trust_remote_code",
    "model_loader_extra_config", "weight_loader_disable_mmap", "watchdog_timeout",
    "dist_timeout", "allow_auto_truncate",
}


# Settings the server always resolves at startup (a transport, a balancing
# method its launcher picks): reported, never a choice the replica's command
# made, so never a config's.
_RESOLVED = {
    "load_balance_method", "encoder_transfer_backend", "mm_feature_transport",
    "speculative_moe_runner_backend", "mm_process_config", "cuda_graph_config",
}
# Settings that only mean something when a feature is on: (prefix, the flag
# that turns it on).
_GATED = (("hicache_", "enable_hierarchical_cache"),
          ("expert_distribution_recorder_", "enable_expert_distribution_metrics"))


def _unset(value: Any) -> bool:
    return value in (None, False, "", "auto") or value == {} or value == []


def _resolved(name: str, value: Any, default: Any, info: dict[str, Any]) -> bool:
    """Whether the server reports this because it resolved it at startup,
    not because the command set it."""
    if name in _RESOLVED:
        return True
    if default is None and isinstance(value, (dict, list)):
        return True  # a structure computed at startup (batch sizes, a config)
    return any(name.startswith(prefix) and not info.get(gate) for prefix, gate in _GATED)


class LiveImportRefused(ValueError):
    def __init__(self, message: str, code: str = "invalid", status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status


def server_info(address: str, *, timeout: float = 10.0) -> dict[str, Any]:
    base = address if address.startswith("http") else f"http://{address}"
    last = ""
    for path in ("/get_server_info", "/server_info"):
        try:
            response = httpx.get(base.rstrip("/") + path, timeout=timeout)
        except httpx.HTTPError as exc:
            raise LiveImportRefused(f"the replica at {address} did not answer: {exc}",
                                    code="replica_unreachable", status=502) from exc
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                return body
        last = f"{path} answered {response.status_code}"
    raise LiveImportRefused(
        f"the replica at {address} does not publish its arguments ({last}). Only SGLang does; "
        "import the recipe or command it was started with instead",
        code="not_supported")


def _vocabulary(session: Session, image: str, version: str) -> EngineVocabulary | None:
    query = select(EngineVocabulary).where(EngineVocabulary.status != "failed")
    if image:
        query = query.where(EngineVocabulary.image == image)
    elif version:
        query = query.where(EngineVocabulary.engine == "sglang",
                            EngineVocabulary.engine_version == version)
    else:
        return None
    return session.scalars(query.order_by(EngineVocabulary.id.desc()).limit(1)).first()


def _same(value: Any, default: Any) -> bool:
    if value == default or (_unset(value) and _unset(default)):
        return True
    if value is None or default is None:
        return value in (None, False, "", []) and default in (None, False, "", [])
    return str(value).lower() == str(default).lower()


def _flag_text(name: str, value: Any) -> list[str]:
    flag = "--" + name.replace("_", "-")
    if value is True:
        return [flag]
    if isinstance(value, (list, tuple)):
        return [flag, *[str(v) for v in value]]
    if isinstance(value, dict):
        import json

        return [flag, json.dumps(value, separators=(",", ":"))]
    return [flag, str(value)]


def import_live(session: Session, endpoint_id: str, image: str = "") -> ledger.Found:
    """The replica's config, as a recipe found (not yet recorded)."""
    try:
        ref = discovery.endpoint_ref(endpoint_id)
    except ValueError as exc:
        raise LiveImportRefused(str(exc), code="not_found", status=404) from exc
    info = server_info(ref.address)
    version = str(info.get("version") or "")
    vocab = _vocabulary(session, image, version)
    if vocab is None:
        raise LiveImportRefused(
            ("the platform has not read this image's flags yet: GET /engine/vocabulary?image="
             f"{image}, then import again") if image else
            (f"no recorded image runs SGLang {version or '(unknown version)'}: name the image "
             "the replica runs ({\"live\": {\"endpoint\", \"image\"}})"),
            code="vocabulary_missing")
    defaults = {}
    for entry in vocab.entries or []:
        if isinstance(entry, dict) and entry.get("name") and entry.get("kind", "flag") == "flag":
            defaults[normal_flag(entry["name"])] = entry.get("default")
    args: list[str] = []
    dropped: list[str] = []
    resolved: list[str] = []
    model_path = str(info.get("model_path") or "")
    for key, value in sorted(info.items()):
        name = normal_flag(key)
        if name in _PLACEMENT:
            if name not in ("model_path",) and not _same(value, defaults.get(name)):
                dropped.append(f"{key} (where it listens or logs, not how it serves)")
            continue
        if name not in defaults:
            continue  # state the server reports, not an argument
        if _same(value, defaults[name]) or value in (None, False):
            continue
        if _resolved(name, value, defaults[name], {normal_flag(k): v for k, v in info.items()}):
            resolved.append(name)
            continue
        args += _flag_text(name, value)
    command = ["python3", "-m", "sglang.launch_server", "--model-path", model_path or "MODEL",
               *args]
    found = parse(shlex.join(command))
    found_recipe = with_image(found.recipe, vocab.image)
    # The command carries no image (the vocabulary's is set after), nor the
    # weights' path (the target's): neither is something dropped.
    notes = [n for n in found.notes if "no image in the command" not in n
             and "weights were at" not in n]
    if resolved:
        notes.append("left out, as the server resolves them at startup rather than taking them "
                     f"from its command: {', '.join(sorted(resolved))}")
    return ledger.Found(recipe=found_recipe, notes=[*notes, *dropped],
                        model=ref.model, origin_ref=f"{ref.address} (SGLang {version})")
