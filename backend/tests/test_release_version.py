"""The API, mock engine, and default deployment should identify the same release."""

import json
import tomllib
from pathlib import Path

import yaml

from app.core.platform_settings import ARENA_DEFAULTS
from app.main import app
from app.schemas.settings import ArenaSettingsOut


def test_release_versions():
    root = Path(__file__).resolve().parents[2]
    chart = yaml.safe_load((root / "deploy/helm/llm-autotune/Chart.yaml").read_text())
    backend = tomllib.loads((root / "backend/pyproject.toml").read_text())
    frontend = json.loads((root / "frontend/package.json").read_text())
    assert app.version == chart["appVersion"] == backend["project"]["version"]
    assert app.version == frontend["version"]
    mock = f"llm-autotune-mock-engine:{app.version}"
    assert ARENA_DEFAULTS["smoke_check_image"] == ArenaSettingsOut().smoke_check_image == mock
