"""Pure parsing of retained task configuration for display consumers."""

from __future__ import annotations

import copy
import tomllib
from typing import Any

from ge_api.services.task_storage import task_storage_reachable
from ge_core.ports.storage import ObjectStorage


def parsed_task_toml(
    task_toml: str,
) -> tuple[dict[str, Any] | None, dict[str, object] | None]:
    """The parsed task.toml and Harbor's verifier modes; each None when a stored file no
    longer parses or no longer passes the pinned Harbor's validation."""
    try:
        config = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError:
        return None, None
    try:
        return config, effective_verifier_modes(config)
    except ValueError:
        return config, None


def effective_verifier_modes(config: dict[str, object]) -> dict[str, object]:
    """Harbor's verifier mode for the task and for each step, as a run resolves them;
    a step with no mode of its own inherits the task's."""
    from harbor.models.task.config import TaskConfig
    from harbor.models.task.verifier_mode import (
        resolve_step_verifier_mode,
        resolve_task_verifier_mode,
    )

    # Harbor's before-validators rewrite the mapping they get; keep the caller's intact.
    task = TaskConfig.model_validate(copy.deepcopy(config))
    return {
        "task": resolve_task_verifier_mode(task).value,
        "steps": [resolve_step_verifier_mode(task, s).value for s in task.steps or []],
    }


async def stored_evaluation_mode(storage: ObjectStorage, archive_digest: str) -> str:
    """Read evaluation mode from an immutable bundle, including draft revisions."""
    from ge_core.bundle import read_bundle_files
    from ge_core.evaluation import task_evaluation_mode

    with task_storage_reachable(storage):
        files = await read_bundle_files(storage, archive_digest, ["task.toml"])
    raw = files.get("task.toml")
    if raw is None:
        raise ValueError("task bundle has no task.toml")
    return task_evaluation_mode(tomllib.loads(raw.decode("utf-8"))).value
