"""A separate verifier built FROM the task image rebuilds it, so its build gets
the task's clock too."""

from unittest.mock import AsyncMock

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_image_sources import source_task, with_build_clock

from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.source_environment import SourceDockerEnvironment


async def test_the_verifier_start_builds_under_the_task_build_clock(
    tmp_path, monkeypatch
):
    """featurebench: a 3,600 s image (36.8 GB) under a 900 s verifier FROM it; the
    verifier's start now builds under 4,500 s."""
    root = with_build_clock(source_task(tmp_path / "task"), 3600.0)
    monkeypatch.setattr(DockerEnvironment, "start", AsyncMock())
    build = AsyncMock(return_value={"main": "built:tests"})
    monkeypatch.setattr(TaskImageBuilder, "build", build)
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir(parents=True)
    env = SourceDockerEnvironment(
        environment_dir=root / "tests",
        environment_name="verifier-clock",
        session_id="verifier-clock",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(docker_image=None, build_timeout_sec=900.0),
    )
    try:
        await env.start(False)
        build.assert_awaited_once_with(4500.0)
    finally:
        if env._source_builder:
            await env._source_builder.close()
