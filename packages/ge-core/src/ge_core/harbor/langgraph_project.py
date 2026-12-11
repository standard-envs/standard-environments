"""A LangGraph plugin's graph folder, staged for Harbor's LangGraph agent with the
packages its graph imports."""

from __future__ import annotations

import re
import shutil
from importlib.metadata import requires
from importlib.resources import files
from pathlib import Path
from typing import Any

#: The ge_cli_core files a graph reads; the venv Harbor builds holds no `ge_cli_core`.
GE_CLI_CORE_FILES = ("__init__.py", "linear_shapes.py", "sensitive-key-policy.json")
#: The extra whose pins are what a LangGraph plugin's graph imports.
RUNNER_EXTRA = "langgraph-runner"


def runner_pins() -> list[str]:
    """The pins of ge-core's `langgraph-runner` extra, read from its own metadata."""
    # A compound marker is left unmatched on purpose: the pyproject test compares
    # these pins with the extra as written, so a pin that needs one fails it.
    marker = re.compile(rf"\s*;\s*extra\s*==\s*['\"]{RUNNER_EXTRA}['\"]\s*$")
    return [
        marker.sub("", pin) for pin in requires("ge-core") or () if marker.search(pin)
    ]


def stage_project(graph_dir: Path, dest: Path) -> dict[str, Any]:
    """Copy the graph and its ge_cli_core files to `dest`; the result is the Harbor
    LangGraph agent's `project_path` and `dependency_overrides` kwargs."""
    # `dest` is the caller's own scratch folder, replaced on purpose; no caller
    # stages a graph over itself.
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(graph_dir, dest)
    # A graph that ships its own `ge_cli_core/` fails here on purpose; `exist_ok` would
    # lay the pinned files over that package unannounced. No plugin graph has one.
    (dest / "ge_cli_core").mkdir()
    for name in GE_CLI_CORE_FILES:
        (dest / "ge_cli_core" / name).write_bytes(
            files("ge_cli_core").joinpath(name).read_bytes()
        )
    return {"project_path": str(dest), "dependency_overrides": runner_pins()}
