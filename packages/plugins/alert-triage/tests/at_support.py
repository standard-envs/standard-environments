"""Paths the alert-triage tests share: the plugin, the graph project it runs, and the recorded data."""

import importlib
import sys
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).parent
PLUGIN = HERE.parent
GRAPH = PLUGIN / "src" / "graph"
DATA = HERE / "data"
REPO_ROOT = PLUGIN.parents[2]


WORLD = PLUGIN / "evals" / "generator" / "world"


def world_module(name: str) -> ModuleType:
    """One of the eval's fakes, imported as its sidecar does, from the one world folder."""
    if str(WORLD) not in sys.path:
        sys.path.insert(0, str(WORLD))
    module = importlib.import_module(name)
    assert Path(module.__file__ or "").parent == WORLD, f"{name} came from {module.__file__}, not the eval's world"
    return module


def plugin_root() -> Path:
    """The folder of plugins the repo ships."""
    return PLUGIN.parent
