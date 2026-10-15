"""Shared eligibility policy for Harbor grader-only retries."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.harbor import Trial
from ge_api.db.tables.tasks import Task
from ge_api.services.task_runtime import verifier_environment_mode
from ge_api.services.task_storage import TaskStorageUnreachable, task_storage_reachable
from ge_api.services.visibility import visible_to
from ge_core.bundle import read_bundle_files
from ge_core.harbor.regrade_policy import harbor_regrade_refusal
from ge_core.ports.identity import Principal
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
    """Why a gcpbatch launch grades this task in place instead of in a grader phase;
    grading retries use Harbor's own rule (`stored_task_regrade_reasons`)."""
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
    """Read the immutable task's task.toml and apply Harbor's regrade rule."""
    if task.archive_digest is None:
        return ["task has no stored bundle"]
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, task.archive_digest, ["task.toml"])
        if "task.toml" not in files:
            return ["task bundle has no task.toml"]
        refusal = harbor_regrade_refusal(files["task.toml"].decode("utf-8"))
        return [refusal] if refusal is not None else []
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


@dataclass(frozen=True, slots=True)
class RegradeTaskChoice:
    """One version of a trial's task a grading retry may target, and why not."""

    task: Task
    refusal: str | None


async def regrade_task_choices(
    session: AsyncSession,
    trial: Trial,
    *,
    principal: Principal,
    storage: ObjectStorage,
) -> list[RegradeTaskChoice]:
    """Every version of the trial's task (same org and name) the principal can
    see, newest first, each with Harbor's reason it cannot be regraded."""
    if trial.task_id is None:
        return []
    own = await session.get(Task, trial.task_id)
    if own is None:
        return []
    versions = await session.scalars(
        sa.select(Task)
        .where(Task.org == own.org, Task.name == own.name, visible_to(principal))
        .order_by(Task.version.desc())
    )
    return [
        RegradeTaskChoice(
            task=task,
            refusal=task_regrade_refusal_reason(
                await stored_task_regrade_reasons(task, storage=storage)
            ),
        )
        for task in versions
    ]


def default_regrade_choice(
    choices: Sequence[RegradeTaskChoice], trial: Trial
) -> RegradeTaskChoice | None:
    """The trial's own version when it is regradable, else the newest that is;
    with none regradable, the own version (or the newest) to name the refusal."""
    own = next((c for c in choices if c.task.task_id == trial.task_id), None)
    if own is not None and own.refusal is None:
        return own
    return next(
        (c for c in choices if c.refusal is None), own or next(iter(choices), None)
    )
