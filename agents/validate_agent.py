"""Check a portable Agent without importing the application or running its image."""

import argparse
import sys
from pathlib import Path

import yaml
from jsonschema import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.workspaces.agent_manifest import MAX_BYTES, SCHEMA, validate  # noqa: F401

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    try:
        with args.manifest.open("rb") as stream:
            manifest = validate(stream.read(MAX_BYTES + 1))
    except ValidationError as error:
        parser.error(f"invalid field at {error.json_path} ({error.validator})")
    except (yaml.YAMLError, ValueError, TypeError, RecursionError, OSError):
        parser.error("invalid or unreadable agent manifest")
    print(f"{manifest['kind']}@{manifest['version']} OK")
