#!/usr/bin/env python3
"""Check that each plugin's ruff `banned-api` list covers the boundary.

A plugin imports the platform only through `app.plugin_api`, and another
plugin only through the `public` module of one it requires. Ruff enforces
that from the list in each plugin's pyproject.toml; this checks the list is
complete, so a new module in the platform or in the Hub is not a quiet hole.
Run from the repository root; exits 1 on a gap.
"""

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "plugins"

# Infrastructure / cluster-driver knobs belong in Core (`backend/app`), never in plugins.
FORBIDDEN_PLUGIN_TOKENS = (
    "AUTOTUNE_K8S_",
    "AUTOTUNE_HUB_WEIGHTS_PROBE_IMAGE",
    "docker.io/library/busybox",
    "busybox:",
)


def modules(package_dir: Path, prefix: str) -> set[str]:
    return {
        f"{prefix}.{p.stem if p.suffix == '.py' else p.name}"
        for p in package_dir.iterdir()
        if (p.suffix == ".py" or (p.is_dir() and (p / "__init__.py").exists()))
        and p.name != "__init__.py"
    }


def main() -> int:
    core = modules(ROOT / "backend/app", "app") - {"app.plugin_api"}
    packages = {
        p.parent.name.removeprefix("autotune_"): p.parent
        for p in PLUGINS.glob("*/backend/autotune_*/plugin.py")
    }
    gaps = []
    for name, package in sorted(packages.items()):
        config = tomllib.loads((package.parent / "pyproject.toml").read_text())
        lint = config["tool"]["ruff"]["lint"]
        banned = set(lint["flake8-tidy-imports"]["banned-api"])
        required = set()
        source = (package / "plugin.py").read_text()
        for other in packages:
            if other != name and f'"{other}"' in source.split("requires=", 1)[-1].split(")", 1)[0]:
                required.add(other)
        wanted = set(core)
        for other, other_package in packages.items():
            if other == name:
                continue
            if other in required:
                wanted |= modules(other_package, other_package.name) - {
                    f"{other_package.name}.public"
                }
            else:
                wanted.add(other_package.name)
        missing = wanted - banned
        if missing:
            gaps.append(f"{name}: not banned: {', '.join(sorted(missing))}")
        for py in sorted(package.rglob("*.py")):
            text = py.read_text()
            for token in FORBIDDEN_PLUGIN_TOKENS:
                if token in text:
                    rel = py.relative_to(ROOT)
                    gaps.append(f"{name}: {rel} references Core-only infra token {token!r}")
    hub_frontend = PLUGINS / "hub" / "frontend"
    if hub_frontend.exists():
        gaps.append(
            "hub: plugins/hub/frontend must not exist; Hub UI lives exclusively in baseline-hub"
        )
    for fe in sorted(PLUGINS.glob("*/frontend/**/*")):
        if (
            fe.is_file()
            and fe.suffix in {".ts", ".tsx", ".vue", ".js", ".mjs"}
            and "hub/public" in fe.read_text()
        ):
            rel = fe.relative_to(ROOT)
            gaps.append(f"{rel} imports retired hub/public frontend module")
    for gap in gaps:
        print(gap)
    if not gaps:
        print(f"boundaries complete for {', '.join(sorted(packages))}")
    return 1 if gaps else 0


if __name__ == "__main__":
    sys.exit(main())
