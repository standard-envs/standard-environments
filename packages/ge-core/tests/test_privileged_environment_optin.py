"""A task's own `[metadata.ge] privileged_environment = true` lets its agent environment
run privileged or Sysbox services on a wholly public network, and nothing else."""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_task_resources import BASE

from ge_core.harbor.compose_networks import (
    egress_controlled_phases,
    validate_compose_networks,
)
from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.image_build import TaskImageBuilder
from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
from ge_core.harbor.source_environment import SourceDockerEnvironment
from ge_core.harbor.task_compose import validate_task_compose
from ge_core.task_resources import task_resources

# The benchmark-conversion eval's shape: the agent drives a Docker-in-Docker daemon.
DIND = (
    "services:\n"
    "  main:\n"
    "    environment: {DOCKER_HOST: 'tcp://docker:2375'}\n"
    "  docker:\n"
    "    image: docker:dind\n"
    "    privileged: true\n"
    "    cpus: 2\n"
    "    mem_limit: 4g\n"
)
SYSBOX = DIND.replace("privileged: true", "runtime: sysbox-runc")
OPT_IN = "[metadata.ge]\nprivileged_environment = true\n"
ALLOWLIST = (
    "[environment]\nnetwork_mode = 'allowlist'\nallowed_hosts = ['example.com']\n"
)
NO_NETWORK = "[environment]\nnetwork_mode = 'no-network'\n"


def task(tmp_path, config="", compose=DIND, role="environment"):
    """A task folder whose task.toml appends *config* inside BASE's [metadata] table."""
    (tmp_path / "task.toml").write_text(BASE + config)
    directory = tmp_path / role
    directory.mkdir(parents=True)
    (directory / "docker-compose.yaml").write_text(compose)
    return directory


def test_without_the_opt_in_a_privileged_environment_is_refused(tmp_path):
    """The default stays closed at import, admission and sizing."""
    task(tmp_path)
    with pytest.raises(ValueError, match="key 'privileged' on service 'docker'"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="privileged"):
        task_resources(tmp_path)


def test_an_opt_in_set_to_false_changes_nothing(tmp_path):
    """An explicit false is the default."""
    task(tmp_path, "[metadata.ge]\nprivileged_environment = false\n")
    with pytest.raises(ValueError, match="key 'privileged' on service 'docker'"):
        validate_task_compose(tmp_path)


def test_the_opt_in_admits_a_privileged_environment_on_a_public_network(tmp_path):
    """Import, admission and sizing admit the opted-in Docker-in-Docker sidecar."""
    task(tmp_path, OPT_IN)
    validate_task_compose(tmp_path)  # import and run admission
    opted = task_resources(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    task(plain, compose=DIND.replace("    privileged: true\n", ""))
    assert opted == task_resources(
        plain
    )  # sizing reads the file; the flag changes none


def test_the_opt_in_admits_the_sysbox_runtime_on_a_public_network(tmp_path):
    """Import, admission and sizing admit `runtime: sysbox-runc` for `privileged`."""
    task(tmp_path, OPT_IN, SYSBOX)
    validate_task_compose(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    task(plain, compose=SYSBOX.replace("    runtime: sysbox-runc\n", ""))
    assert task_resources(tmp_path) == task_resources(plain)


def test_without_the_opt_in_the_sysbox_runtime_is_refused(tmp_path):
    """The runtime key opens only under the opt-in, at import, admission and sizing."""
    task(tmp_path, compose=SYSBOX)
    with pytest.raises(ValueError, match="key 'runtime' on service 'docker'"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="runtime"):
        task_resources(tmp_path)


@pytest.mark.parametrize(
    "value",
    [
        "runc",
        "io.containerd.runc.v2",
        "nvidia",
        "sysbox-runc-dev",
        "Sysbox-Runc",
        "''",
        "['sysbox-runc']",
        "true",
    ],
)
def test_only_the_exact_sysbox_runtime_opens(tmp_path, value):
    """Any other runtime, in any type, stays refused even under the opt-in."""
    task(tmp_path, OPT_IN, SYSBOX.replace("sysbox-runc", value))
    with pytest.raises(ValueError, match="may only be sysbox-runc"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="may only be sysbox-runc"):
        task_resources(tmp_path)


@pytest.mark.parametrize("compose", [DIND, SYSBOX], ids=["privileged", "sysbox"])
@pytest.mark.parametrize("network", [ALLOWLIST, NO_NETWORK], ids=["allowlist", "none"])
def test_the_opt_in_is_refused_under_a_restricted_network(tmp_path, network, compose):
    """A privileged or Sysbox service needs a wholly public agent network."""
    task(tmp_path, OPT_IN + network, compose)
    with pytest.raises(ValueError, match="needs a wholly public agent network"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="needs a wholly public agent network"):
        task_resources(tmp_path)


@pytest.mark.parametrize("value", ["'true'", "1", "'yes'", "[true]"])
def test_a_malformed_opt_in_is_refused(tmp_path, value):
    """Only a TOML boolean opts in; anything else is refused, never read as true."""
    task(tmp_path, f"[metadata.ge]\nprivileged_environment = {value}\n")
    with pytest.raises(ValueError, match="must be true or false"):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "service",
    [
        "privileged: 'true'",
        "cgroup: host",
        "ulimits: {stack: -1}",
        "devices: ['/dev/sda:/dev/sda']",
        "volumes: ['/var/run/docker.sock:/var/run/docker.sock']",
        "volumes: ['/etc:/host-etc']",
        "cap_add: [SYS_ADMIN]",
        "security_opt: [seccomp:unconfined]",
        "pid: host",
        "userns_mode: host",
    ],
)
def test_the_opt_in_unlocks_only_privileged_and_the_sysbox_runtime(tmp_path, service):
    """Only the boolean privileged flag and runtime: sysbox-runc open; host paths,
    devices, cgroup, stack limits and capabilities stay refused."""
    task(
        tmp_path,
        OPT_IN,
        f"services:\n  docker:\n    image: docker:dind\n    {service}\n",
    )
    with pytest.raises(ValueError):
        validate_task_compose(tmp_path)


def test_sysbox_replaces_privileged_rather_than_joining_it(tmp_path):
    """A service setting both cannot start on Sysbox, so the pair is refused."""
    task(
        tmp_path,
        OPT_IN,
        DIND.replace(
            "    privileged: true\n", "    privileged: true\n    runtime: sysbox-runc\n"
        ),
    )
    with pytest.raises(ValueError, match="in place of privileged: true"):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize("opted", [False, True])
def test_a_dedicated_verifier_never_gets_the_sysbox_runtime(tmp_path, opted):
    """Verifier services keep their own key set, whatever the agent opt-in says."""
    directory = task(
        tmp_path,
        OPT_IN,
        "services:\n  judge:\n    runtime: sysbox-runc\n",
        role="tests",
    )
    with pytest.raises(ValueError, match="key 'runtime' on service 'judge'"):
        validate_compose_networks(
            directory / "docker-compose.yaml",
            dedicated_verifier=True,
            privileged_environment=opted,
        )


def test_a_separate_verifier_starting_from_the_environment_counts_as_its_network(
    tmp_path,
):
    """With no tests image or compose, Harbor starts the verifier from environment/."""
    task(
        tmp_path,
        OPT_IN + "[verifier]\nenvironment_mode = 'separate'\n"
        "[verifier.environment]\nnetwork_mode = 'allowlist'\n"
        "allowed_hosts = ['example.com']\n",
    )
    assert egress_controlled_phases(tmp_path) == {"environment"}
    with pytest.raises(ValueError, match="needs a wholly public agent network"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="needs a wholly public agent network"):
        task_resources(tmp_path)


@pytest.mark.parametrize(
    "environment_class", [GuardedDockerEnvironment, PinnedDockerEnvironment]
)
async def test_a_runtime_egress_sidecar_refuses_the_opt_in(
    tmp_path, monkeypatch, environment_class
):
    """A run-level restricted network counts even when task.toml declares public."""
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    directory = task(tmp_path, OPT_IN)
    monkeypatch.setattr(
        DockerEnvironment, "_egress_control_kernel_support", staticmethod(lambda: True)
    )
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = environment_class(
        environment_dir=directory,
        environment_name="privileged-optin",
        session_id="privileged-optin",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="task:test"),
        network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK),
    )
    assert env._enable_egress_control
    with pytest.raises(ValueError, match="needs a wholly public agent network"):
        await env.start(False)
    start.assert_not_awaited()


async def test_the_opt_in_opens_only_the_compose_file_harbor_loads(
    tmp_path, monkeypatch
):
    """Harbor loads environment/docker-compose.yaml; a .yml beside it stays refused."""
    directory = task(tmp_path, OPT_IN)
    (directory / "docker-compose.yaml").rename(directory / "docker-compose.yml")
    with pytest.raises(ValueError, match="key 'privileged' on service 'docker'"):
        validate_task_compose(tmp_path)
    with pytest.raises(ValueError, match="key 'privileged' on service 'docker'"):
        task_resources(tmp_path)
    monkeypatch.setattr(DockerEnvironment, "start", AsyncMock())
    env = GuardedDockerEnvironment(
        environment_dir=directory,
        environment_name="privileged-optin",
        session_id="privileged-optin",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="task:test"),
    )
    with pytest.raises(ValueError, match="key 'privileged' on service 'docker'"):
        await env.start(False)


@pytest.mark.parametrize("key", ["privileged: true", "runtime: sysbox-runc"])
def test_the_opt_in_never_reaches_a_shared_verifier_directory(tmp_path, key):
    """Only the agent environment is unlocked; a tests folder keeps its own policy."""
    task(
        tmp_path,
        OPT_IN + "[verifier]\nenvironment_mode = 'shared'\n",
        f"services:\n  judge:\n    {key}\n",
        role="tests",
    )
    with pytest.raises(
        ValueError, match=f"key '{key.split(':')[0]}' on service 'judge'"
    ):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "environment_class", [GuardedDockerEnvironment, PinnedDockerEnvironment]
)
@pytest.mark.parametrize(
    ("config", "admitted"),
    [(OPT_IN, True), ("", False), (OPT_IN + ALLOWLIST, False)],
    ids=["opted-in", "not-opted-in", "opted-in-under-allowlist"],
)
async def test_environment_start_applies_the_same_rule(
    tmp_path, monkeypatch, environment_class, config, admitted
):
    """At start, too; the declared allowlist counts even where this host's kernel
    gives Harbor no egress firewall (the runtime config here is public)."""
    directory = task(tmp_path, config)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = environment_class(
        environment_dir=directory,
        environment_name="privileged-optin",
        session_id="privileged-optin",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="task:test"),
    )
    if admitted:
        await env.start(False)
        start.assert_awaited_once_with(False)
        return
    with pytest.raises(ValueError, match="privileged"):
        await env.start(False)
    start.assert_not_awaited()


@pytest.mark.parametrize(
    ("opt_in", "allowlist", "admitted"),
    [(True, False, True), (False, False, False), (True, True, False)],
    ids=["opted-in", "not-opted-in", "opted-in-under-allowlist"],
)
async def test_source_built_start_checks_before_building(
    tmp_path, monkeypatch, opt_in, allowlist, admitted
):
    """The source-built runtime applies the rule before any image build starts."""
    from test_image_sources import source_task

    root = source_task(tmp_path / "task")
    config = (root / "task.toml").read_text()
    if opt_in:
        config = config.replace(
            'image_policy = "on_demand"\n',
            'image_policy = "on_demand"\nprivileged_environment = true\n',
        )
    if allowlist:
        config = config.replace(
            'docker_image = "task-base:1"\n',
            'docker_image = "task-base:1"\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["example.com"]\n',
        )
    (root / "task.toml").write_text(config)
    (root / "environment" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n    privileged: true\n"
    )
    start = AsyncMock()
    build = AsyncMock(return_value={"main": "built:task"})
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(TaskImageBuilder, "build", build)
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir()
    env = SourceDockerEnvironment(
        environment_dir=root / "environment",
        environment_name="privileged-optin",
        session_id="privileged-optin",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(docker_image=None),
    )
    try:
        if admitted:
            await env.start(False)
            start.assert_awaited_once_with(False)
            build.assert_awaited_once()
            return
        with pytest.raises(ValueError, match="privileged"):
            await env.start(False)
        start.assert_not_awaited()
        build.assert_not_awaited()
    finally:
        if env._source_builder:
            await env._source_builder.close()
