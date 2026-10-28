"""Authored Compose validation leaves Harbor's event loop responsive."""

import asyncio
from threading import Event
from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_image_sources import source_task

from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
from ge_core.harbor.source_environment import SourceDockerEnvironment


@pytest.mark.parametrize(
    "environment_class",
    [GuardedDockerEnvironment, PinnedDockerEnvironment, SourceDockerEnvironment],
)
async def test_compose_validation_allows_loop_progress_before_startup(
    tmp_path, monkeypatch, environment_class
):
    """The loop can release an in-progress validation before builds or Docker start."""
    root = source_task(tmp_path / "task")
    directory = root / "environment"
    (directory / "docker-compose.yaml").write_text("services:\n  main:\n    build: .\n")
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir()
    env = environment_class(
        environment_dir=directory,
        environment_name="responsive",
        session_id="responsive",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(),
    )
    loop = asyncio.get_running_loop()
    validations = []
    validate = env._validate_task_compose

    def validate_while_loop_progresses():
        """Require a loop callback to release the real synchronous validation."""
        released = Event()
        loop.call_soon_threadsafe(released.set)
        assert released.wait(2), "Compose validation blocked the event loop"
        validate()
        validations.append(True)

    async def build_after_validation(builder, timeout):
        """Source preparation follows a completed, responsive pre-build guard."""
        assert len(validations) == 1
        return {"main": "built:task"}

    start = AsyncMock()
    monkeypatch.setattr(env, "_validate_task_compose", validate_while_loop_progresses)
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(TaskImageBuilder, "build", build_after_validation)
    try:
        await env.start(False)
        start.assert_awaited_once_with(False)
        assert len(validations) == (
            2 if environment_class is SourceDockerEnvironment else 1
        )
    finally:
        if isinstance(env, SourceDockerEnvironment) and env._source_builder:
            await env._source_builder.close()
