"""Locate Harbor trials without descending into copied workspaces."""

from collections import defaultdict
from collections.abc import Iterable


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
                    "agent/trajectory.json",
                } or (
                    leaf.startswith("agent/")
                    and leaf.endswith("/trajectory.json")
                    and leaf.count("/") == 2
                ):
                    groups[job].add(trial)
    return {job: tuple(sorted(names)) for job, names in sorted(groups.items())}
