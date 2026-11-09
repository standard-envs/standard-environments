"""Paths the alert-triage tests share: the plugin, the graph project it runs, and the recorded data."""

from pathlib import Path

HERE = Path(__file__).parent
PLUGIN = HERE.parent
GRAPH = PLUGIN / "src" / "graph"
DATA = HERE / "data"
REPO_ROOT = PLUGIN.parents[2]


def plugin_root() -> Path:
    """The folder of plugins the repo ships."""
    return PLUGIN.parent
