"""The portable examples must work with the same hosting code as registered kinds."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from app.core.platform_settings import AGENT_REGISTRATION_DEFAULTS
from app.workspaces.hosting import check_pod

AGENTS = Path(__file__).resolve().parents[2] / "agents"


@pytest.fixture
def validator(monkeypatch):
    monkeypatch.syspath_prepend(str(AGENTS))
    import validate_agent

    Draft202012Validator.check_schema(validate_agent.SCHEMA)
    return validate_agent.validate


@pytest.mark.parametrize("example", ["minimal/agent.yaml", "multi-container.yaml"])
def test_portable_pod(validator, example):
    manifest = validator((AGENTS / example).read_bytes())
    assert validator(json.dumps(manifest).encode()) == manifest
    limits = {**AGENT_REGISTRATION_DEFAULTS, "require_digest_pin": True}
    pod = check_pod(manifest["pod"], limits=limits)
    for registered, original in zip(pod["containers"], manifest["pod"]["containers"], strict=True):
        assert all(registered[k] == v for k, v in original.items())


def test_manifest_rejects_unsafe_or_ambiguous_inputs(validator):
    data = (AGENTS / "multi-container.yaml").read_bytes()
    for extra in (b"contract: '2'\n", b"token: x\n", b"extensions: &x {}\n"):
        with pytest.raises((ValueError, ValidationError)):
            validator(data + extra)
    for field, value in [
        ("image", "example.org/runtime:latest"),
        ("name", "sandbox"),
        ("securityContext", {"privileged": True}),
        ("mounts", {"/ws": "../host"}),
        ("env", {"TOKEN": "embedded"}),
    ]:
        doc = validator(data)
        doc["pod"]["containers"][0][field] = value
        with pytest.raises((ValueError, ValidationError)):
            validator(json.dumps(doc).encode())
    for field, value in [
        ("schema_version", "2"),
        ("hosting", "external"),
        ("params", {"llm_max_tokens": -1}),
        ("params", {"unknown": 1}),
        ("params_schema", {"$ref": "https://example.invalid"}),
        ("extensions", {"unsafe": {"args": ["run"]}}),
    ]:
        with pytest.raises(ValidationError):
            validator(json.dumps({**validator(data), field: value}).encode())


@pytest.mark.parametrize("field, value", [
    ("params", {"depth": {"default": 1, "min": 2}}),
    ("params", {"token": "secret"}),
    ("params", {"style": {"default": "one", "choices": ["two"]}}),
    ("params", {"depth": {"$ref": "https://example.test"}}),
    ("values", {"llm_context": "arbitrary"}),
    ("values", {"llm_thinking": "$(TOKEN)"}),
    ("values", {"llm_max_tokens": True}),
    ("values", {"unexpected": 5}),
])
def test_v2_rejects_invalid_declarations_and_values(validator, field, value):
    doc = validator((AGENTS / "multi-container-v2.yaml").read_bytes())
    with pytest.raises((ValidationError, ValueError)):
        validator(json.dumps({**doc, field: value}).encode())


@pytest.mark.parametrize("cpu", ["0.01", "0.0001", "1.0001", "100.5m", "1e3", "-1"])
def test_fractional_cpu_requires_whole_millicores_at_or_above_minimum(validator, cpu):
    doc = validator((AGENTS / "minimal/agent-v2.yaml").read_bytes())
    doc["pod"]["containers"][0]["cpu"] = cpu
    with pytest.raises(ValidationError):
        validator(json.dumps(doc).encode())
