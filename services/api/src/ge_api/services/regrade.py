"""Shared eligibility policy for Harbor grader-only retries."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from typing import Any

from ge_api.db.tables.tasks import Task
from ge_api.services.task_runtime import verifier_environment_mode
from ge_api.services.task_storage import TaskStorageUnreachable, task_storage_reachable
from ge_core.bundle import read_bundle_files
from ge_core.ports.storage import ObjectStorage


class RegradeEligibilityUnavailable(RuntimeError):
    """Stored task eligibility could not be determined right now."""


def task_regrade_reasons(task_toml: str) -> list[str]:
    """Why Harbor cannot regrade recorded artifacts for this task."""
    try:
        config = tomllib.loads(task_toml)
    except tomllib.TOMLDecodeError as exc:
        return [f"task.toml is not valid TOML: {exc}"]
    return config_regrade_reasons(config)


def config_regrade_reasons(config: Mapping[str, Any]) -> list[str]:
    """Why Harbor cannot regrade a task whose parsed task.toml is *config*."""
    return regrade_reasons(
        has_explicit_steps=bool(config.get("steps")),
        verifier_environment_mode=verifier_environment_mode(config),
    )


def regrade_reasons(
    *, has_explicit_steps: bool, verifier_environment_mode: str | None
) -> list[str]:
    """Why Harbor cannot regrade a task with these indexed runtime facts: such a task
    is graded in place on gcpbatch and refused by the regrade endpoints."""
    reasons: list[str] = []
    if has_explicit_steps:
        reasons.append(
            "task has [[steps]]; Harbor regrade does not support multi-step tasks"
        )
    if verifier_environment_mode != "separate":
        reasons.append(
            "task verifier resolves to shared mode; the grader phase needs "
            '[verifier] environment_mode = "separate" so it can grade from '
            "recorded artifacts"
        )
    return reasons


async def stored_task_regrade_reasons(
    task: Task, *, storage: ObjectStorage
) -> list[str]:
    """Read the immutable task's task.toml and apply the shared regrade policy."""
    if task.archive_digest is None:
        return ["task has no stored bundle"]
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, task.archive_digest, ["task.toml"])
        if "task.toml" not in files:
            return ["task bundle has no task.toml"]
        return task_regrade_reasons(files["task.toml"].decode("utf-8"))
    except TaskStorageUnreachable:
        # An outage, not an ineligible task: a submit answers 503 to retry.
        raise
    except Exception as exc:
        raise RegradeEligibilityUnavailable(
            "stored task regrade eligibility is unavailable"
        ) from exc


def task_regrade_refusal_reason(reasons: list[str]) -> str | None:
    """Render one stable refusal shared by projections and mutations."""
    return "task cannot be regraded: " + "; ".join(reasons) if reasons else None
