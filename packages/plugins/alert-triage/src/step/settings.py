"""The step's settings, read by the intake's loader, and the folder the sandboxed roles read."""

from pathlib import Path

from ..intake.settings import CONFIG, Settings, load_settings

#: The agent's folder: the policy, skills and target rows the sandboxed roles read.
GRAPH = Path(__file__).resolve().parents[1] / "graph"

__all__ = ["CONFIG", "GRAPH", "Settings", "load_settings"]
