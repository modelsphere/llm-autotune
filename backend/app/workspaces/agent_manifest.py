"""Offline hosted manifest checks. Does not pull images, register or run an agent."""

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, ValidationError

MAX_BYTES = 64 * 1024
CREDENTIAL = re.compile(r"(^|_)(token|api_key|password|secret)$", re.IGNORECASE)


class ManifestLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.peek_event().anchor is not None:
            raise ValueError("anchors and aliases are not supported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = {}
        for key, value in node.value:
            name = self.construct_object(key, deep=deep)
            if not isinstance(name, str) or name in mapping:
                raise ValueError("expected unique string keys")
            mapping[name] = self.construct_object(value, deep=deep)
        return mapping


# Keep validation offline. Only these closed scalar declarations may be evaluated.
SCHEMA = json.loads(Path(__file__).with_name("agent-v2.schema.json").read_text())
V1 = deepcopy(SCHEMA)
V1["properties"]["schema_version"] = {"const": "1"}
V1["properties"]["params_schema"] = V1["$defs"]["legacy"]
V1["properties"]["params"] = V1["properties"].pop("values")
V1["dependentRequired"] = {"params": ["params_schema"]}
FORMATS = {"1": Draft202012Validator(V1), "2": Draft202012Validator(SCHEMA)}
KEYS = {"choices": "enum", "min": "minimum", "max": "maximum", "max_length": "maxLength"}
PARAMS = Draft202012Validator({"$defs": SCHEMA["$defs"], **SCHEMA["properties"]["params"]})
LEGACY = Draft202012Validator({"$defs": SCHEMA["$defs"], **SCHEMA["$defs"]["legacy"]})


def _type(value):
    if type(value) not in (str, bool, float, int):
        raise ValueError("invalid parameter type")
    return {bool: "boolean", str: "string", int: "integer", float: "number"}[type(value)]


def definitions(params: dict) -> dict:
    """Compact declarations -> internal scalar schema shared with existing registered kinds."""
    PARAMS.validate(params)
    props, required = {}, []
    for key, option in params.items():
        if not isinstance(option, dict):
            option = {"default": option}
        if option.get("required"):
            required.append(key)
        item = {KEYS.get(k, k): value for k, value in option.items() if k != "required"}
        if "default" in item and "type" not in item and "enum" not in item:
            item["type"] = _type(item["default"])
        props[key] = item
    if not props:
        return {}
    return {
        "type": "object",
        "properties": props,
        "additionalProperties": False,
        **({"required": sorted(required)} if required else {}),
    }


def compact(spec: dict) -> dict:
    options = {}
    reverse = {v: k for k, v in KEYS.items()}
    for key, prop in spec.get("properties", {}).items():
        item = {reverse.get(k, k): v for k, v in prop.items()}
        if key in spec.get("required", []):
            item["required"] = True
        if (
            "default" in item
            and "choices" not in item
            # Browsers serialize 1.0 as 1. Preserve support for fractional values.
            and item.get("type") != "number"
            and item.get("type") == _type(item["default"])
        ):
            item.pop("type")
        options[key] = item["default"] if set(item) == {"default"} else item
    return options


def _finite(data):
    if (
        len(json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode())
        > MAX_BYTES
    ):
        raise ValueError("manifest exceeds 64 KiB")


def validate_extensions(data: dict):
    _finite(data)
    Draft202012Validator({"$defs": SCHEMA["$defs"], **SCHEMA["properties"]["extensions"]}).validate(
        data
    )


def validate_spec(spec: dict, pod: dict) -> None:
    _finite(spec)
    props = spec.get("properties", {})
    if spec:
        # Validate the declaration before constructing any validator from submitted data.
        legacy = {
            **spec,
            "properties": {
                key: {k: v for k, v in rule.items() if k != "default"}
                for key, rule in props.items()
            },
        }
        LEGACY.validate(legacy)
        if not set(spec.get("required", [])) <= set(props):
            raise ValueError("required parameter is undeclared")
        for key, rule in props.items():
            if ("minimum" in rule or "maximum" in rule) and rule.get("type") not in (
                "integer",
                "number",
                None,
            ):
                raise ValueError("bounds require numeric parameters")
            if "maxLength" in rule and rule.get("type") not in ("string", None):
                raise ValueError("max_length requires a string")
            if CREDENTIAL.search(key):
                raise ValueError("credentials cannot be parameters")
            if rule.get("minimum", float("-inf")) > rule.get("maximum", float("inf")):
                raise ValueError("minimum exceeds maximum")
            if "default" in rule:
                _scalar(rule["default"])
                Draft202012Validator(rule).validate(rule["default"])
    for c in pod.get("containers", []):
        for value in c.get("env", {}).values():
            if value.startswith("{params.") and value[8:-1] not in props:
                raise ValueError("undeclared parameter binding")


def _scalar(value):
    if type(value) not in (str, int, float, bool) or (
        isinstance(value, str) and (len(value) > 1024 or "\0" in value or "$(" in value)
    ):
        raise ValueError("expected a bounded scalar parameter")


def resolve(spec: dict, values: dict) -> dict:
    validate_spec(spec, {})
    if not isinstance(values, dict):
        raise ValueError("parameters must be an object")
    props = spec.get("properties", {})
    params = {key: v["default"] for key, v in props.items() if "default" in v}
    params.update(values)
    _finite(params)
    for value in params.values():
        _scalar(value)
    Draft202012Validator(
        {
            "type": "object",
            "properties": props,
            "additionalProperties": False,
            "required": spec.get("required", []),
        }
    ).validate(params)
    return params


def registered_params(kind, values, *, strict=True) -> dict:
    """Enforce closed parameters in Arena. Keep untyped product agents compatible."""
    spec = kind.params_schema or {}
    if not isinstance(values, dict):
        raise ValueError("parameters must be an object")
    if not spec and not strict:
        return dict(values)
    try:
        validate_spec(spec, kind.pod or {})
        return resolve(spec, values)
    except (ValueError, TypeError, KeyError, AttributeError, ValidationError) as exc:
        raise ValueError("invalid or undeclared agent parameters") from exc


def inspect_manifest(doc: dict) -> tuple[dict, dict | None]:
    _finite(doc)
    if not isinstance(doc, dict):
        raise ValueError("expected a manifest object")
    version = doc.get("schema_version")
    if not isinstance(version, str):
        raise ValueError("expected a schema version")
    FORMATS.get(version, FORMATS["2"]).validate(doc)
    if version == "1":
        spec, values = doc.get("params_schema", {}), doc.get("params")
    else:
        spec, values = definitions(doc.get("params", {})), doc.get("values")
    validate_spec(spec, doc["pod"])
    containers = doc["pod"]["containers"]
    if len({c["name"] for c in containers}) != len(containers):
        raise ValueError("duplicate container name")
    connected = False
    for c in containers:
        env = c.get("env", {})
        connected |= {"{api}", "{workspace}", "{token}"} <= set(env.values())
        for key, value in env.items():
            if CREDENTIAL.search(key) and value not in ("{token}", "{llm.api_key}"):
                raise ValueError("credential fields require a platform binding")
            if "$(" in value:
                raise ValueError("environment expansion is not supported")
    if not connected:
        raise ValueError("a runtime container must bind api, workspace and token")
    return spec, resolve(spec, values) if values is not None else None


def parse(data: bytes) -> dict:
    if len(data) > MAX_BYTES:
        raise ValueError("manifest exceeds 64 KiB")

    # JSON numbers with exponents must not turn into strings in YAML 1.1.
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except json.JSONDecodeError:
        doc = yaml.load(data.decode("utf-8"), Loader=ManifestLoader)
    return doc


def validate(data: bytes) -> dict:
    doc = parse(data)
    inspect_manifest(doc)
    return doc


def export_agent(row, values: dict | None = None) -> dict[str, Any]:
    """Positive list only. Never serialize a resolved Pod, database row or workspace."""
    try:
        params = compact(row.params_schema or {})
        pod = deepcopy(row.pod)
        for c in pod["containers"]:
            for key in ("workdir", "command", "mounts", "env"):
                if not c.get(key):
                    c.pop(key, None)
        doc = {
            "schema_version": "2",
            "kind": row.kind,
            "version": row.version,
            "hosting": row.hosting,
            "contract": row.contract,
            "pod": pod,
        }
        if row.description:
            doc["description"] = row.description
        if row.capabilities:
            doc["capabilities"] = list(row.capabilities)
        if row.manifest_extensions:
            doc["extensions"] = row.manifest_extensions
        if params:
            doc["params"] = params
        if values is not None:
            resolved = registered_params(row, values)
            if params:
                doc["values"] = resolved
        inspect_manifest(doc)
        return doc
    except (ValidationError, TypeError, AttributeError, KeyError, ValueError) as exc:
        # A legacy registration may use tags. Identify the container without
        # echoing a private image reference or any other submitted value.
        if isinstance(exc, ValidationError) and exc.validator == "pattern":
            match list(exc.absolute_path):
                case ["pod", "containers", int(index), "image"]:
                    raise ValueError(
                        f"pod.containers[{index}].image requires a valid image reference "
                        "pinned by @sha256. Verify all digests and register a new version."
                    ) from exc
        raise ValueError("this version cannot be exported as a hosted manifest") from exc
