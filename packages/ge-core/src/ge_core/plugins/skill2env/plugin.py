"""Built-in registration for NVIDIA Research's Skill2Env converter."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ge_core.config import Settings
from ge_core.plugins.registry import TaskCreationPlugin
from ge_core.plugins.skill2env.contracts import GENERATION_KIND
from ge_core.ports.runner import JobRunner
from ge_core.ports.storage import ObjectStorage

if TYPE_CHECKING:
    from ge_core.adapters.gcp_batch_runner import GcpBatchClients


def build_runner(
    settings: Settings,
    storage: ObjectStorage,
    clients: Callable[[], Awaitable[GcpBatchClients]] | None,
) -> JobRunner | None:
    """Bind the explicit local backend or the existing authenticated Batch estate."""
    if settings.skill2env.backend == "docker":
        from ge_core.plugins.skill2env.local_runner import Skill2EnvLocalRunner

        return Skill2EnvLocalRunner(settings)
    if clients is None:
        return None
    from ge_core.plugins.skill2env.gcp_runner import Skill2EnvGcpRunner

    return Skill2EnvGcpRunner(settings, clients)


def execution_environment(settings: Settings) -> str:
    """Read the conversion backend selected by the operator."""
    return settings.skill2env.backend


# The worker binds job admission and phase-image preparation; conversions default off.
PLUGIN = TaskCreationPlugin(
    plugin_id="skill2env",
    title="Skill2Env",
    job_kind=GENERATION_KIND,
    environment="gcpbatch",
    attribution_url="https://github.com/NVlabs/Skill2Env",
    owns_native_auth=True,
    runner_factory=build_runner,
    environment_resolver=execution_environment,
    runner_module="ge_core.plugins.skill2env.runtime",
    runner_images=(
        ("generation", "generator_image"),
        ("validation", "validation_image"),
    ),
)
