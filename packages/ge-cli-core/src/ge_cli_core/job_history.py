"""Locate Harbor trials without descending into copied workspaces."""

from collections import defaultdict
from collections.abc import Iterable

from ge_cli_core.task_layout import is_step_name
from ge_cli_core.team import SEAT_PATH

DEFAULT_ARTIFACT = "agent/trajectory.json"


def artifact_step_name(path: str) -> str | None:
    """Use Harbor's shared path-component contract for per-step artifacts."""
    segments = path.split("/")
    return (
        segments[1]
        if len(segments) == 4
        and segments[0] == "steps"
        and segments[2:] == ["agent", "trajectory.json"]
        and is_step_name(segments[1])
        else None
    )


def valid_artifact_path(path: str) -> bool:
    """Recognize combined, root, step and team member playback paths."""
    return (
        path in {DEFAULT_ARTIFACT, "agent/root-trajectory.json"}
        or artifact_step_name(path) is not None
        or SEAT_PATH.fullmatch(path) is not None
    )


def job_trials(paths: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Return job and trial names relative to one selected task root."""
    groups: dict[str, set[str]] = defaultdict(set)
    for path in paths:
        match path.split("/", 3):
            case ["jobs", job, trial, leaf]:
                if leaf in {
                    "result.json",
                    "lock.json",
                    "verifier/reward.json",
                    "verifier/reward-details.json",
                } or valid_artifact_path(leaf):
                    groups[job].add(trial)
    return {job: tuple(sorted(names)) for job, names in sorted(groups.items())}


def history_member(path: str, jobs: dict[str, tuple[str, ...]]) -> bool:
    """Keep shared job files, the Harbor audit and each recognized trial subtree."""
    match path.split("/", 3):
        case ["jobs", job, _] if job in jobs:
            return True
        case ["jobs", job, trial, leaf] if job in jobs:
            return trial in jobs[job] or (
                trial == "audit" and leaf.startswith("artifacts/")
            )
        case _:
            return False
