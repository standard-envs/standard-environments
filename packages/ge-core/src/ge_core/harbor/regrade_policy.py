"""What Harbor's grader-only regrade needs from a recorded trial and its task."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from harbor.models.task.config import TaskConfig
from harbor.models.task.verifier_mode import (
    VerifierEnvironmentMode,
    resolve_step_verifier_mode,
    resolve_task_verifier_mode,
)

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


def recorded_trial_complete(
    trial_dir: TaskPath, recorded_steps: Sequence[str] | None = None
) -> bool:
    """A recorded trial Harbor's regrade can replay: its config and result, an
    `agent/` folder and artifacts manifest in every unit, one per *recorded_steps*."""
    units = recorded_units(trial_dir)
    if recorded_steps and sorted(units) != sorted(recorded_steps):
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


def harbor_regrade_refusal(
    task_toml: str, recorded_steps: Sequence[str] | None = None
) -> str | None:
    """Why Harbor's regrade cannot verify this task from recorded artifacts, or None:
    Harbor's `check_task_regradable`, and with *recorded_steps* its same-steps rule."""
    try:
        config = TaskConfig.model_validate_toml(task_toml)
    except Exception as exc:  # Harbor raises TOML and validation errors alike
        return f"task.toml is not a valid Harbor task: {exc}"
    names = [step.name for step in config.steps or []]
    if recorded_steps is not None and list(recorded_steps) != names:
        return (
            f"task steps {names or 'none'} differ from the recorded trial's "
            f"{list(recorded_steps) or 'none'}; Harbor replays the same ordered steps"
        )
    if config.steps:
        shared = [
            step.name
            for step in config.steps
            if resolve_step_verifier_mode(config, step)
            != VerifierEnvironmentMode.SEPARATE
        ]
        if shared:
            return (
                "shared-mode verifier step(s) "
                f"{', '.join(shared)} need the live agent container; regrade needs "
                'environment_mode = "separate" for every step'
            )
        return None
    if resolve_task_verifier_mode(config) != VerifierEnvironmentMode.SEPARATE:
        return (
            "task verifier resolves to shared mode; regrade needs "
            '[verifier] environment_mode = "separate" to grade from recorded artifacts'
        )
    return None
