"""The files under each step's `agent/`: one listing, and reads within one budget."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from ge_api.services.trial_artifacts import (
    ResolvedTrialArtifacts,
    _read_agent_files,
    agent_paths,
)
from ge_cli_core.harbor.task_instruction import is_step_name
from ge_cli_core.task_layout import STEPS_DIR
from ge_core.storage_stream import ReadBudget


def list_agent_files(
    resolved: ResolvedTrialArtifacts, pattern: re.Pattern[str], budget: ReadBudget
) -> dict[str, list[str]]:
    """The files that match *pattern* under each step's `agent/`, and under the trial's
    own for "", in one order everywhere; a TooLarge past *budget*. Blocking."""
    found: dict[str, list[str]] = {}
    for path in agent_paths(resolved, budget):
        home, _, file = path.partition("/")
        step = ""
        if home == STEPS_DIR:
            step, _, file = file.partition("/")
            home, _, file = file.partition("/")
            if not is_step_name(step):
                continue
        if home == "agent" and pattern.fullmatch(file):
            found.setdefault(step, []).append(file)
    return {step: sorted(files) for step, files in sorted(found.items())}


def read_agent_files(
    resolved: ResolvedTrialArtifacts,
    step: str,
    files: Iterable[str],
    suffixes: tuple[str, ...],
    max_bytes: int,
    budget: ReadBudget,
) -> Iterator[list[bytes]]:
    """Read *files* of a step's `agent/`, or of the trial's own for "", as `agent_files`
    does, each charged to *budget*. Blocking."""
    home = (STEPS_DIR, step, "agent") if step else ("agent",)
    return _read_agent_files(resolved, home, files, suffixes, max_bytes, budget)
