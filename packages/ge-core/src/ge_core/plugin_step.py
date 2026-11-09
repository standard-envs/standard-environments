"""What a plugin's trusted step and the run agree on: the context both functions get,
the files `before` hands each role's HOME, and how the roles ended for `after`."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from ge_core.pinned_clis import plain_file
from ge_core.plugin_trigger import load_plugin_function
from ge_core.run_plugins import Plugin


@dataclass(frozen=True, slots=True)
class StepContext:
    """What a step may use, with no role's secret or gateway key in it: the run's
    identity, the job's project and Google token, and two folders outside every HOME."""

    plugin: str
    analysis_id: UUID
    target_ids: tuple[str, ...]
    #: The Google project of the job's own account.
    project: str
    #: A Google access token of the job's own account (refreshed per call).
    token: Callable[[], str]
    #: The run's staged inputs, scrubbed before any agent started.
    inputs: Path
    #: A folder `before` and `after` share, outside every role's HOME.
    work: Path


@dataclass(frozen=True, slots=True)
class RoleOutcome:
    """How one role ended: whether it ran, its exit code and error, its report folder
    in its HOME, and the files there the run scanned (read with `report_file`)."""

    role: str
    ran: bool = False
    exit_code: int | None = None
    error: str | None = None
    report: Path | None = None
    scanned: frozenset[str] = frozenset()

    def report_file(self, relative: str) -> Path | None:
        """The plain scanned file *relative* in this role's report folder, or None when
        it was not scanned, is absent, a link, or outside the folder."""
        if self.report is None or relative not in self.scanned:
            return None
        root = self.report.resolve()
        if root != self.report:  # the agent replaced the folder or a parent with a link
            return None
        path = root / relative
        return path if plain_file(root, path) else None


@dataclass(frozen=True, slots=True)
class StepOutcome:
    """Every declared role in order, as it ended, and why the run failed if it did."""

    roles: Mapping[str, RoleOutcome]
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Whether nothing failed, `before` included."""
        return self.error is None


#: Role name to the files `before` puts in that role's HOME: a path in the HOME to its
#: text, or to a local file or folder that is copied (links in it stay links).
RoleFiles = Mapping[str, Mapping[str, Path | str]]
Before = Callable[[StepContext], RoleFiles]
#: What `after` returns is kept on the run's event, for the next intake to read.
After = Callable[[StepContext, StepOutcome], Mapping[str, Any] | None]


def load_step(found: Plugin) -> tuple[Before | None, After | None]:
    """The `before` and `after` functions *found*'s `[step]` names, each None if not."""
    spec = found.manifest.step
    if spec is None:
        return None, None
    before = None if spec.before is None else load_plugin_function(found, spec.before)
    after = None if spec.after is None else load_plugin_function(found, spec.after)
    return before, after
