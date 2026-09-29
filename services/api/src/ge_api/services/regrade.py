"""Shared eligibility policy for Harbor grader-only retries."""

from __future__ import annotations

import tomllib

from ge_api.db.tables.tasks import Task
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
    reasons: list[str] = []
    if config.get("steps"):
        reasons.append(
            "task has [[steps]]; Harbor regrade does not support multi-step tasks"
        )
    verifier = config.get("verifier") or {}
    mode = verifier.get("environment_mode")
    if mode is None and verifier.get("environment") is not None:
        mode = "separate"
    if mode != "separate":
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
        files = await read_bundle_files(storage, task.archive_digest, ["task.toml"])
        if "task.toml" not in files:
            return ["task bundle has no task.toml"]
        return task_regrade_reasons(files["task.toml"].decode("utf-8"))
    except Exception as exc:
        raise RegradeEligibilityUnavailable(
            "stored task regrade eligibility is unavailable"
        ) from exc


def task_regrade_refusal_reason(reasons: list[str]) -> str | None:
    """Render one stable refusal shared by projections and mutations."""
    return "task cannot be regraded: " + "; ".join(reasons) if reasons else None
