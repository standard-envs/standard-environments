"""What the trial's opening and closing drivers share: the one settings file, the plugin as the runner finds it, and
the step's context as the runner builds it."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

from ge_core.plugin_step import StepContext
from ge_core.run_plugins import Plugin, plugin

PLUGIN = Path(__file__).resolve().parents[3]
CASES = PLUGIN / "evals" / "generator" / "cases"


@dataclass(frozen=True)
class Replay:
    """What the drivers cannot read from the world's two volumes or the plugin: the case, the project the world
    serves, the run's id, and the folders the run uses."""

    case: str
    project: str
    analysis_id: UUID
    #: The run's staged inputs, outside every HOME.
    inputs: Path
    #: The folder `before` and `after` share, outside every HOME.
    work: Path
    #: Triage's HOME: `before`'s files and the inputs are laid here, and its report folder is read from here.
    home: Path
    #: Written last by the opening driver; the healthcheck waits for it.
    done: Path

    @classmethod
    def made(cls, case: str, project: str, root: Path, home: Path) -> Replay:
        """The settings for `case` in `project`: the run's id fixed by the case's name, the step's folders in `root`."""
        analysis_id = uuid5(NAMESPACE_URL, f"alert-triage-eval/{case}")
        return cls(case, project, analysis_id, root / "inputs", root / "work", home, root / "opened")

    def write(self, path: Path) -> None:
        """Write the settings to `path` as JSON."""
        path.write_text(json.dumps({key: str(value) for key, value in asdict(self).items()}, indent=2))

    @classmethod
    def read(cls, path: Path) -> Replay:
        """The settings `write` put at `path`."""
        raw = json.loads(path.read_text())
        paths = {key: Path(raw[key]) for key in ("inputs", "work", "home", "done")}
        return cls(raw["case"], raw["project"], UUID(raw["analysis_id"]), **paths)

    def context(self, found: Plugin, token: Callable[[], str]) -> StepContext:
        """The step's context, as `run_plugin` in `ge_core/plugin_exec.py` builds it."""
        # An event run's one target is its own run (`_target_ids` in `ge_worker/plugin_runs.py`).
        ids = (str(self.analysis_id),)
        return StepContext(found.name, self.analysis_id, ids, self.project, token, self.inputs, self.work)


def found() -> Plugin:
    """The plugin this folder belongs to, read through its manifest as the runner and worker read it."""
    return plugin(PLUGIN.name, PLUGIN.parent)
