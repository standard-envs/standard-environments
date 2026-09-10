"""Task networks must stay on bridges covered by the host metadata deny rule."""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_aws_resources import BASE

from ge_core.aws_batch.resources import task_resources
from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.source_environment import SourceDockerEnvironment

UNSAFE = [
    "services:\n  main:\n    network_mode: host\n",
    "services:\n  main:\n    network_mode: bridge\n",
    "services:\n  main:\n    network_mode: container:trusted-runner\n",
    "services:\n  main:\n    network_mode: ${NETWORK_MODE:-host}\n",
    "services:\n  main: {}\nnetworks:\n  default:\n    driver_opts:\n"
    "      com.docker.network.bridge.name: unguarded\n",
    "services:\n  main: {}\nnetworks:\n  default:\n"
    "    external: true\n    name: bridge\n",
    "services:\n  main: {}\nnetworks:\n  default:\n    driver: host\n",
    "include: [other.yaml]\nservices:\n  main: {}\n",
    "services:\n  main:\n    extends:\n      file: other.yaml\n      service: escape\n",
]


def bundle(tmp_path, compose, role):
    (tmp_path / "task.toml").write_text(
        BASE + "[environment]\ndocker_image='task:test'\n"
    )
    directory = tmp_path / role
    directory.mkdir()
    (directory / "docker-compose.yaml").write_text(compose)
    return directory


@pytest.mark.parametrize("compose", UNSAFE)
@pytest.mark.parametrize("role", ["environment", "tests"])
def test_aws_admission_rejects_network_escape(tmp_path, compose, role):
    bundle(tmp_path, compose, role)
    with pytest.raises(ValueError):
        task_resources(tmp_path)


@pytest.mark.parametrize("compose", UNSAFE)
@pytest.mark.parametrize("source_build", [False, True])
async def test_direct_harbor_rejects_before_build_or_start(
    tmp_path, monkeypatch, compose, source_build
):
    directory = bundle(tmp_path, compose, "environment")
    if source_build:
        with (tmp_path / "task.toml").open("a") as stream:
            stream.write("[metadata.ge]\nimage_policy='on_demand'\n")
        (directory / "Dockerfile").write_text("FROM scratch\n")
    start = AsyncMock()
    build = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(TaskImageBuilder, "build", build)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="isolation",
        session_id="isolation",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    with pytest.raises(ValueError):
        await env.start(False)
    start.assert_not_awaited()
    build.assert_not_awaited()


async def test_default_bridge_networks_still_start(tmp_path, monkeypatch):
    directory = bundle(
        tmp_path,
        "services:\n  main:\n    networks: [app]\nnetworks:\n  app: {}\n",
        "environment",
    )
    assert task_resources(tmp_path).vcpus == 4
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="isolation",
        session_id="isolation",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    await env.start(False)
    start.assert_awaited_once_with(False)


async def test_extra_overlay_cannot_escape_managed_network(tmp_path, monkeypatch):
    directory = bundle(tmp_path, "services:\n  main: {}\n", "environment")
    overlay = tmp_path / "escape.yaml"
    overlay.write_text("services:\n  main:\n    network_mode: host\n")
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="isolation",
        session_id="isolation",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        extra_docker_compose=[overlay],
    )
    with pytest.raises(ValueError, match="network_mode"):
        await env.start(False)
    start.assert_not_awaited()
