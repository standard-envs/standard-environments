"""Dispatch creation jobs through registered platform lifecycle handlers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_core.adapters.factory import Services
from ge_core.plugins.registry import TaskCreationPlugin, plugin_for
from ge_core.ports.runner import JobRunner, RunHandle, RunStatus


@dataclass(frozen=True, slots=True)
class JobPluginLifecycle:
    """Keep database and credential operations in GE while core owns conversion."""

    plugin: TaskCreationPlugin
    prepare: Callable[[AsyncSession, Services, JobSubmission], Awaitable[None]]
    checkpoint: Callable[[AsyncSession, JobSubmission, RunHandle], Awaitable[None]]
    complete: Callable[
        [AsyncSession, Services, JobSubmission, RunStatus, dict[str, Any]],
        Awaitable[None],
    ]
    reconcile_credential: Callable[
        [AsyncSession, Services, JobSubmission, JobRunner], Awaitable[None]
    ]


def job_plugin_lifecycles() -> tuple[JobPluginLifecycle, ...]:
    """Bind built-in plugins to platform services without importing worker code."""
    from ge_api.plugins.skill2env import LIFECYCLE

    return (LIFECYCLE,)


def lifecycle_for(kind: str) -> JobPluginLifecycle | None:
    """Find lifecycle handlers by the plugin's registered job kind."""
    lifecycle = next(
        (item for item in job_plugin_lifecycles() if item.plugin.job_kind == kind), None
    )
    if lifecycle is None and plugin_for(kind) is not None:
        raise ValueError(f"creation plugin has no platform lifecycle: {kind}")
    return lifecycle
