"""What the trial's opening and closing drivers share: the one settings file, the plugin as the runner finds it, the
job's project, and the step's context as the runner builds it."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import google.auth

from ge_core.plugin_step import StepContext
from ge_core.run_plugins import Plugin, plugin

PLUGIN = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Replay:
    """What the drivers cannot read from the world's two volumes or the plugin's `plugin.toml` and `src/`, all `main`
    holds of it: the case, its mail's Gmail id, the run's id, and the folders the run uses."""

    case: str
    #: The Gmail id of the case's recorded mail, which the world delivered.
    mail: str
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
    def made(cls, case: str, mail: str, root: Path, home: Path) -> Replay:
        """The settings for `case`: the run's id fixed by the case's name, the step's folders in `root`."""
        analysis_id = uuid5(NAMESPACE_URL, f"alert-triage-eval/{case}")
        return cls(case, mail, analysis_id, root / "inputs", root / "work", home, root / "opened")

    def write(self, path: Path) -> None:
        """Write the settings to `path` as JSON."""
        path.write_text(json.dumps({key: str(value) for key, value in asdict(self).items()}, indent=2))

    @classmethod
    def read(cls, path: Path) -> Replay:
        """The settings `write` put at `path`."""
        raw = json.loads(path.read_text())
        paths = {key: Path(raw[key]) for key in ("inputs", "work", "home", "done")}
        return cls(raw["case"], raw["mail"], UUID(raw["analysis_id"]), **paths)

    def context(self, found: Plugin, project: str, token: Callable[[], str]) -> StepContext:
        """The step's context, as `run_plugin` in `ge_core/plugin_exec.py` builds it."""
        # An event run's one target is its own run (`_target_ids` in `ge_worker/plugin_runs.py`).
        ids = (str(self.analysis_id),)
        return StepContext(found.name, self.analysis_id, ids, project, token, self.inputs, self.work)


def found() -> Plugin:
    """The plugin this folder belongs to, read through its manifest as the runner and worker read it."""
    return plugin(PLUGIN.name, PLUGIN.parent)


def job_project() -> str:
    """The project google-auth reports for the job's key; the runner has none of its own (the order names it)."""
    _, project = google.auth.default()
    if not project:
        raise ValueError("the job's credentials name no project")
    return str(project)
