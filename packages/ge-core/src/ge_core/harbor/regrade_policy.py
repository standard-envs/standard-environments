"""What Harbor's grader-only regrade needs from a recorded trial and its task."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from harbor.models.task.config import TaskConfig
from harbor.models.trial.result import ContainerStateRecord, StepResult, TrialResult
from harbor.trial.regrade import container_state_problem
from pydantic import ValidationError

from ge_core.task_tree import TaskPath


def agent_outputs_recorded(payload: Mapping[str, Any]) -> bool:
    """True when every agent run of the trial recorded a result: each step's for a
    multi-step trial (Harbor leaves the top level null there), else the trial's own."""
    steps = payload.get("step_results")
    if isinstance(steps, list) and steps:
        return all(
            isinstance(step, Mapping) and step.get("agent_result") is not None
            for step in steps
        )
    return payload.get("agent_result") is not None


def recorded_units[P: TaskPath](trial_dir: P) -> dict[str, P]:
    """Where a recorded trial keeps its agent outputs, by step name: each
    `steps/<name>/` of a multi-step trial (none at the top), else "" for the trial."""
    steps = trial_dir / "steps"
    if steps.is_dir():
        return {
            p.name: p
            for p in sorted(steps.iterdir(), key=lambda p: p.name)
            if p.is_dir()
        }
    return {"": trial_dir}


def artifact_manifests[P: TaskPath](trial_dir: P) -> dict[str, P]:
    """Every artifacts manifest a recorded trial holds, by relative path: the trial's
    own and each step's, whichever exist (Harbor writes per step for multi-step)."""
    found: dict[str, P] = {}
    top = trial_dir / "artifacts" / "manifest.json"
    if top.is_file():
        found["artifacts/manifest.json"] = top
    for name, unit in recorded_units(trial_dir).items():
        manifest = unit / "artifacts" / "manifest.json"
        if name and manifest.is_file():
            found[f"steps/{name}/artifacts/manifest.json"] = manifest
    return found


def recorded_state_paths(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Each container state folder a trial's result names, relative to the trial:
    the trial's own and every step's (Harbor's `container_state.path`)."""
    records = [payload.get("container_state")]
    steps = payload.get("step_results")
    if isinstance(steps, list):
        records += [s.get("container_state") for s in steps if isinstance(s, Mapping)]
    return tuple(
        str(r["path"])
        for r in records
        if isinstance(r, Mapping) and isinstance(r.get("path"), str)
    )


def recorded_trial_complete(
    trial_dir: TaskPath, recorded: Mapping[str, Any] | None = None
) -> bool:
    """A recorded trial Harbor's regrade can replay: its config and result, an
    `agent/` folder and artifacts manifest per unit, and each named state manifest."""
    units = recorded_units(trial_dir)
    recorded_steps = recorded_step_names(recorded) if recorded is not None else ()
    if recorded_steps and sorted(units) != sorted(recorded_steps):
        return False
    states = recorded_state_paths(recorded) if recorded is not None else ()
    for state in states:
        parts = PurePosixPath(state).parts
        if not parts or PurePosixPath(state).is_absolute() or ".." in parts:
            return False
        folder = trial_dir
        for part in parts:
            folder = folder / part
        if not (folder / "manifest.json").is_file():
            return False
    return (
        (trial_dir / "config.json").is_file()
        and (trial_dir / "result.json").is_file()
        and bool(units)
        and all(
            (unit / "agent").is_dir()
            and (unit / "artifacts" / "manifest.json").is_file()
            for unit in units.values()
        )
    )


def recorded_step_names(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """The ordered step names a recorded trial ran; empty for a single-step trial."""
    steps = payload.get("step_results")
    if not isinstance(steps, list):
        return ()
    return tuple(
        str(step.get("step_name")) for step in steps if isinstance(step, Mapping)
    )


def _recorded_view(payload: Mapping[str, Any]) -> TrialResult:
    """The parts of a recorded trial's result Harbor's container-state rule reads,
    built without validating the rest of a payload that older Harbor versions wrote."""

    def record(value: object) -> ContainerStateRecord | None:
        """A stored container record, or None when the trial kept none or a
        malformed one (then it is refused as missing, never a 503)."""
        if not isinstance(value, Mapping):
            return None
        try:
            return ContainerStateRecord.model_validate(value)
        except ValidationError:
            return None

    steps = payload.get("step_results")
    return TrialResult.model_construct(
        container_state=record(payload.get("container_state")),
        step_results=(
            [
                StepResult.model_construct(
                    step_name=str(step.get("step_name")),
                    container_state=record(step.get("container_state")),
                )
                for step in steps
                if isinstance(step, Mapping)
            ]
            if isinstance(steps, list)
            else None
        ),
    )


def harbor_regrade_refusal(
    task_toml: str, recorded: Mapping[str, Any] | None = None
) -> str | None:
    """Why Harbor's regrade cannot grade *recorded* (a trial's result payload) with
    this task, or None: Harbor's own same-steps and container-state rules."""
    try:
        config = TaskConfig.model_validate_toml(task_toml)
    except Exception as exc:  # Harbor raises TOML and validation errors alike
        return f"task.toml is not a valid Harbor task: {exc}"
    if recorded is None:
        return None
    names = [step.name for step in config.steps or []]
    recorded_steps = list(recorded_step_names(recorded))
    if recorded_steps != names:
        return (
            f"task steps {names or 'none'} differ from the recorded trial's "
            f"{recorded_steps or 'none'}; Harbor replays the same ordered steps"
        )
    # Replaying the agent's filesystem before a shared verifier is the live run's own
    # trust: at launch that verifier already grades in the agent's container with the
    # judge credential (two-vm-gcp-batch.md), and a regrade uses the run owner's
    # credential (Codex review, PR 978).
    return container_state_problem(config, _recorded_view(recorded))
