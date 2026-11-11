"""A separate verifier built FROM the task image rebuilds it under the task's build clock."""

from unittest.mock import AsyncMock

from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_image_sources import source_task

from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.source_environment import SourceDockerEnvironment


async def test_the_verifier_start_builds_under_the_task_build_clock(tmp_path, monkeypatch):
    """featurebench 1.0.2: a 3,600 s environment (a 36.8 GB upstream image) and a 900 s
    verifier that builds FROM it; the verifier's builder rebuilt the environment under
    900 s. It now runs under the task's 3,600 s, the bound Harbor puts on the start."""
    root = source_task(tmp_path / "task")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            '[environment]\ndocker_image = "task-base:1"\n',
            '[environment]\ndocker_image = "task-base:1"\nbuild_timeout_sec = 3600.0\n',
        )
    )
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
        build.assert_awaited_once_with(3600.0)
    finally:
        if env._source_builder:
            await env._source_builder.close()
