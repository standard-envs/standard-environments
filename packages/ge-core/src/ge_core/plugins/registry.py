"""Metadata and runner registration for bundled task-creation tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ge_core.config import Settings
from ge_core.ports.runner import JobRunner
from ge_core.ports.storage import ObjectStorage

if TYPE_CHECKING:
    from ge_core.adapters.gcp_batch_runner import GcpBatchClients


@dataclass(frozen=True, slots=True)
class TaskCreationPlugin:
    """Declare a built-in tool's routing, attribution and runner."""

    plugin_id: str
    title: str
    job_kind: str
    environment: str
    attribution_url: str
    owns_native_auth: bool
    runner_factory: Callable[
        [Settings, ObjectStorage, Callable[[], Awaitable[GcpBatchClients]] | None],
        JobRunner | None,
    ]
    environment_resolver: Callable[[Settings], str] | None = None
    runner_module: str | None = None
    runner_images: tuple[tuple[str, str], ...] = ()

    def execution_environment(self, settings: Settings) -> str:
        """Resolve the operator's backend or retain the registered default."""
        return (
            self.environment_resolver(settings)
            if self.environment_resolver
            else self.environment
        )

    def image_references(self, settings: Settings) -> tuple[str, ...]:
        """Read phase overrides or the registered lane's ordinary runner image."""
        return tuple(
            reference
            for phase, _ in self.runner_images
            if (reference := self.image_reference(settings, phase))
        )

    def image_reference(self, settings: Settings, phase: str) -> str:
        """Resolve a phase override before the execution lane's runner image."""
        configured = getattr(settings, self.plugin_id, None)
        lane = getattr(settings, self.environment, None)
        return str(
            getattr(configured, dict(self.runner_images)[phase], None)
            or getattr(lane, "runner_image", None)
            or ""
        )

    def image_policy_key(self, phase: str) -> str:
        """Namespace the registered phase within its shared execution lane."""
        return f"{self.environment}/{self.plugin_id}/{phase}"


def task_creation_plugins() -> tuple[TaskCreationPlugin, ...]:
    """Return built-in registrations without loading conversion engines at startup."""
    from ge_core.plugins.skill2env.plugin import PLUGIN

    return (PLUGIN,)


def plugin_for(kind: str) -> TaskCreationPlugin | None:
    """Resolve a registered creation kind without changing ordinary Harbor routing."""
    return next((p for p in task_creation_plugins() if p.job_kind == kind), None)
