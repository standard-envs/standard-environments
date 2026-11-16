"""Task networks must stay on bridges covered by the host metadata deny rule."""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_task_resources import BASE

from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.source_environment import SourceDockerEnvironment
from ge_core.harbor.task_compose import validate_task_compose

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
def test_run_admission_rejects_network_escape(tmp_path, compose, role):
    """Run admission refuses every Compose network escape in UNSAFE, whether the file
    sits in the task's environment folder or its tests folder."""
    bundle(tmp_path, compose, role)
    with pytest.raises(ValueError):
        validate_task_compose(tmp_path)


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
    validate_task_compose(tmp_path)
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


@pytest.mark.parametrize(
    "fields",
    [
        "command: !reset null",
        "ports: !reset []",
        "build: !reset null",
        "command: !override [sleep, infinity]",
        "ports: !override [8080:80]",
        "cpus: !reset 64",
    ],
)
async def test_unrelated_compose_tags_pass_admission_and_runtime(
    tmp_path, monkeypatch, fields
):
    directory = bundle(tmp_path, f"services:\n  main:\n    {fields}\n", "environment")
    validate_task_compose(tmp_path)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="tags",
        session_id="tags",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    await env.start(False)
    start.assert_awaited_once_with(False)


@pytest.mark.parametrize("tag", ["!reset", "!override"])
@pytest.mark.parametrize(
    "compose",
    [
        "services:\n  main:\n    network_mode: TAG host\n",
        "services:\n  main: TAG {network_mode: host}\n",
        "services:\n  main: {}\nnetworks: TAG {default: {external: true}}\n",
        "services:\n  main: {}\nnetworks:\n  default: TAG\n"
        "    driver_opts: {com.docker.network.bridge.name: unguarded}\n",
    ],
)
async def test_compose_tags_cannot_hide_network_controls(
    tmp_path, monkeypatch, tag, compose
):
    directory = bundle(tmp_path, compose.replace("TAG", tag), "environment")
    with pytest.raises(ValueError):
        validate_task_compose(tmp_path)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="tags",
        session_id="tags",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    with pytest.raises(ValueError):
        await env.start(False)
    start.assert_not_awaited()


@pytest.mark.parametrize("tag", ["!arbitrary", "!!python/object/apply:os.system"])
def test_compose_loader_rejects_unknown_constructors(tmp_path, tag):
    bundle(tmp_path, f"services:\n  main:\n    command: {tag} [true]\n", "environment")
    with pytest.raises(ValueError, match="invalid task Compose YAML"):
        validate_task_compose(tmp_path)


def test_recursive_compose_alias_refuses_without_recursion_error(tmp_path):
    bundle(
        tmp_path,
        "services:\n  main:\n    command: &cycle [*cycle]\n",
        "environment",
    )
    with pytest.raises(ValueError, match="acyclic"):
        validate_task_compose(tmp_path)


def test_shared_compose_alias_remains_supported(tmp_path):
    bundle(
        tmp_path,
        "services:\n  main:\n    command: &command !override [sleep, infinity]\n"
        "    entrypoint: *command\n",
        "environment",
    )
    validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "field", ["ports: !reset []", "command: !override [sleep, infinity]"]
)
async def test_unrelated_tags_in_extra_overlay_reach_start(
    tmp_path, monkeypatch, field
):
    directory = bundle(tmp_path, "services:\n  main: {}\n", "environment")
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(f"services:\n  main:\n    {field}\n")
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="tags",
        session_id="tags",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        extra_docker_compose=[overlay],
    )
    await env.start(False)
    start.assert_awaited_once_with(False)
