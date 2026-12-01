"""Task Compose privileges follow the resolved agent or dedicated-verifier role.

APEX_COMPOSE below is the real converted fixture at
.ge-data/bundles/sha256-12e7cdc1ef63979a121db0bdc74c0cba26313b801b5f25b8fc9037692c3e5112/
environment/docker-compose.yaml, trimmed of unrelated services.
"""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_task_resources import BASE

from ge_core.harbor.compose_networks import validate_compose_networks
from ge_core.harbor.guarded_environment import GuardedDockerEnvironment
from ge_core.harbor.pinned_environment import PinnedDockerEnvironment
from ge_core.harbor.source_environment import SourceDockerEnvironment
from ge_core.harbor.task_compose import validate_task_compose

UNSAFE_HOST_CONTROL = {
    "privileged": "services:\n  main:\n    privileged: true\n",
    "cap_add": "services:\n  main:\n    cap_add: [SYS_ADMIN]\n",
    "security_opt": "services:\n  main:\n    security_opt: [seccomp:unconfined]\n",
    "devices": "services:\n  main:\n    devices: ['/dev/sda:/dev/sda']\n",
    "userns_mode": "services:\n  main:\n    userns_mode: host\n",
    "pid_host": "services:\n  main:\n    pid: host\n",
    "pid_container": "services:\n  main:\n    pid: container:trusted-runner\n",
    "ipc_host": "services:\n  main:\n    ipc: host\n",
    "ipc_service": "services:\n  main:\n    ipc: service:other\n",
}

UNSAFE_BIND_MOUNTS = {
    "docker_socket": "services:\n  main:\n"
    "    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n",
    "absolute_host_path": "services:\n  main:\n"
    "    volumes: ['/etc/passwd:/etc/passwd']\n",
    "dotdot_escape": "services:\n  main:\n    volumes: ['../outside:/data']\n",
    "context_dir_dotdot_escape": "services:\n  main:\n"
    "    volumes: ['${CONTEXT_DIR}/../outside:/data']\n",
    "long_syntax_bind": "services:\n  main:\n"
    "    volumes:\n      - type: bind\n        source: /etc\n        target: /etc\n",
    "unresolved_substitution": "services:\n  main:\n"
    "    volumes: ['${UNDEFINED}/data:/data']\n",
    "home_directory": "services:\n  main:\n    volumes: ['~/secrets:/secrets']\n",
    "closing_brace_in_the_target": "services:\n  main:\n"
    "    volumes: ['/var/run/docker.sock:/sock}']\n",
    "long_syntax_without_a_type": "services:\n  main:\n"
    "    volumes:\n      - source: /etc\n        target: /etc\n",
    "context_dir_sibling": "services:\n  main:\n"
    "    volumes: ['${CONTEXT_DIR}-sibling/data:/data']\n",
}

SAFE_COMPOSE = {
    # 162 of the bundle store's services mount this: a default inside the braces.
    "context_dir_with_default": "services:\n  main:\n"
    "    volumes: ['${CONTEXT_DIR:-.}/data:/data:ro']\n",
    # gitlab-tasks: the platform's own log folder, named by variable.
    "platform_log_path": "services:\n  main:\n"
    "    volumes: ['${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}']\n",
    "named_volume": "services:\n  main:\n    volumes: ['agent-app:/app']\n"
    "volumes:\n  agent-app: {}\n",
    "tmpfs": "services:\n  main:\n    tmpfs: ['/tmp/scratch:rw,size=2g']\n",
    "relative_in_directory": "services:\n  main:\n    volumes: ['./data:/data']\n",
    "context_dir": "services:\n  main:\n    volumes: ['${CONTEXT_DIR}/data:/data']\n",
}

# The localstack sidecar's real socket mount, from the sha256-12e7cdc1e... bundle,
# with its real `driver: bridge` network and aliases.
APEX_COMPOSE = """services:
  main:
    image: apex-swe-main:0.1.0
    networks: &id001
      demo-network:
        aliases: [client]
    volumes:
    - agent-app:/app
    - task-config:/config
  localstack:
    image: apex-swe-localstack:4.0.3
    environment:
    - SERVICES=s3
    networks:
      demo-network:
        aliases: [localstack]
    volumes:
    - /var/run/docker.sock:/var/run/docker.sock
    - ${CONTEXT_DIR}/data/init-aws.sh:/etc/localstack/init/ready.d/init-aws.sh
  collector:
    image: apex-swe-collector:0.1.0
    volumes:
    - agent-app:/agent-app:ro
    networks: *id001
volumes:
  task-config: null
  agent-app: {}
networks:
  demo-network:
    driver: bridge
"""

# LocalStack here only starts SERVICES=s3, so it never needs the Docker socket
# (ticket 456 decision): the same fixture with that one line dropped.
APEX_COMPOSE_WITHOUT_SOCKET = APEX_COMPOSE.replace(
    "    - /var/run/docker.sock:/var/run/docker.sock\n", ""
)


def bundle(tmp_path, compose, role="environment"):
    (tmp_path / "task.toml").write_text(
        BASE + "[environment]\ndocker_image='task:test'\n"
    )
    directory = tmp_path / role
    directory.mkdir()
    (directory / "docker-compose.yaml").write_text(compose)
    return directory


def environment(tmp_path, directory):
    return SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="host-control",
        session_id="host-control",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )


@pytest.mark.parametrize(
    "compose", UNSAFE_HOST_CONTROL.values(), ids=list(UNSAFE_HOST_CONTROL)
)
def test_host_control_key_refused_at_admission(tmp_path, compose):
    bundle(tmp_path, compose)
    with pytest.raises(ValueError, match="is not permitted"):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "compose", UNSAFE_BIND_MOUNTS.values(), ids=list(UNSAFE_BIND_MOUNTS)
)
def test_bind_mount_escape_refused_at_admission(tmp_path, compose):
    bundle(tmp_path, compose)
    with pytest.raises(ValueError, match="escapes its task directory"):
        validate_task_compose(tmp_path)


# Ways around a denylist of keys. Each is refused because the validator permits
# only the keys real admitted tasks use (census of the bundle store, 2026-09-21).
DENYLIST_BYPASSES = {
    "env_var_source_without_a_slash": "services:\n  main:\n"
    "    volumes: ['$HOME:/host']\n",
    "named_volume_bound_to_a_host_path": "services:\n  main:\n"
    "    volumes: ['data:/data']\n"
    "volumes:\n  data:\n    driver: local\n"
    "    driver_opts: {type: none, o: bind, device: /var/run}\n",
    "external_named_volume": "services:\n  main:\n    volumes: ['data:/data']\n"
    "volumes:\n  data:\n    external: true\n",
    "volumes_from_another_container": "services:\n  main:\n"
    "    volumes_from: ['container:trusted-runner']\n",
    "env_file_outside_the_task": "services:\n  main:\n"
    "    env_file: ['/proc/1/environ']\n",
    "build_context_outside_the_task": "services:\n  main:\n"
    "    build: {context: /, dockerfile: Dockerfile}\n",
    "dockerfile_outside_the_task": "services:\n  main:\n"
    "    build: {context: ., dockerfile: /etc/shadow}\n",
    "dockerfile_above_its_context": "services:\n  main:\n"
    "    build: {context: ., dockerfile: ../../Dockerfile}\n",
    "build_secret": "services:\n  main:\n"
    "    build: {context: ., secrets: [host_key]}\n",
    "uts_host": "services:\n  main:\n    uts: host\n",
    "cgroup_host": "services:\n  main:\n    cgroup: host\n",
    "sysctls": "services:\n  main:\n    sysctls: {net.ipv4.ip_forward: 1}\n",
    "runtime": "services:\n  main:\n    runtime: sysbox-runc\n",
    "privileged_as_a_string": "services:\n  main:\n    privileged: 'true'\n",
    "platform_path_as_a_prefix": "services:\n  main:\n"
    "    volumes: ['${HOST_AGENT_LOGS_PATH}/../..:/host']\n",
    "top_level_include": "include: ['/etc/other-compose.yaml']\n"
    "services:\n  main:\n    image: x\n",
    "top_level_secret_file": "services:\n  main:\n    image: x\n"
    "secrets:\n  shadow:\n    file: /etc/shadow\n",
    "gpu_device_reservation": "services:\n  main:\n    deploy:\n      resources:\n"
    "        reservations:\n          devices: [{capabilities: [gpu]}]\n",
}


@pytest.mark.parametrize(
    "compose", DENYLIST_BYPASSES.values(), ids=list(DENYLIST_BYPASSES)
)
def test_a_way_around_a_key_denylist_is_refused(tmp_path, compose):
    bundle(tmp_path, compose)
    with pytest.raises(ValueError, match="task Compose"):
        validate_task_compose(tmp_path)


def test_every_key_real_admitted_tasks_use_stays_permitted(tmp_path):
    """The 18 service keys and 3 top-level keys the bundle store's 66 files use."""
    bundle(
        tmp_path,
        "services:\n  main:\n    image: x\n    pull_policy: never\n"
        "    environment: [A=1]\n    healthcheck: {test: [CMD, true]}\n"
        "    expose: ['8000']\n    depends_on: [db]\n    ports: ['8000']\n"
        "    command: [sleep, infinity]\n    tmpfs: ['/tmp/x:rw,size=2g']\n"
        "    build: {context: ., dockerfile: Dockerfile}\n"
        "    restart: unless-stopped\n    container_name: main\n"
        "    labels: {a: b}\n    env_file: ['${CONTEXT_DIR}/shared/.env']\n"
        "    shm_size: 512mb\n    volumes: ['agent-app:/app']\n"
        "    deploy: {resources: {limits: {cpus: '${CPUS}', memory: '${MEMORY}'}}}\n"
        "  db:\n    image: y\n"
        "volumes:\n  agent-app: {}\n",
    )
    path = tmp_path / "environment" / "docker-compose.yaml"
    assert validate_compose_networks(path) is not None


@pytest.mark.parametrize("compose", SAFE_COMPOSE.values(), ids=list(SAFE_COMPOSE))
def test_safe_compose_admitted(tmp_path, compose):
    bundle(tmp_path, compose)
    validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "compose", UNSAFE_HOST_CONTROL.values(), ids=list(UNSAFE_HOST_CONTROL)
)
async def test_host_control_key_refused_at_start(tmp_path, monkeypatch, compose):
    directory = bundle(tmp_path, compose)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    with pytest.raises(ValueError, match="is not permitted"):
        await environment(tmp_path, directory).start(False)
    start.assert_not_awaited()


async def test_docker_socket_mount_refused_at_start(tmp_path, monkeypatch):
    directory = bundle(tmp_path, APEX_COMPOSE)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    with pytest.raises(ValueError, match="escapes its task directory"):
        await environment(tmp_path, directory).start(False)
    start.assert_not_awaited()


async def test_apex_swe_compose_without_socket_starts(tmp_path, monkeypatch):
    directory = bundle(tmp_path, APEX_COMPOSE_WITHOUT_SOCKET)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    await environment(tmp_path, directory).start(False)
    start.assert_awaited_once_with(False)


def test_a_task_may_not_ship_a_dotenv_beside_its_compose_file(tmp_path):
    """Compose loads it, and it could define a platform path variable."""
    directory = bundle(tmp_path, SAFE_COMPOSE["platform_log_path"])
    (directory / ".env").write_text("HOST_AGENT_LOGS_PATH=/var/run\n")
    with pytest.raises(ValueError, match="may not ship a .env file"):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize("key", ["env_file", "build", "volumes"])
def test_a_scalar_where_a_list_belongs_names_no_host_path(tmp_path, key):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text(f"services:\n  main:\n    image: x\n    {key}: 5\n")
    assert validate_compose_networks(compose) is not None


def test_a_scalar_deploy_is_refused_not_a_crash(tmp_path):
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services:\n  main:\n    image: x\n    deploy: 5\n")
    with pytest.raises(ValueError, match="deploy on service 'main'"):
        validate_compose_networks(compose)


@pytest.mark.parametrize(
    "payload",
    [
        '!!python/object/apply:os.system ["touch {marker}"]',
        '!!python/object/new:subprocess.Popen [["touch", "{marker}"]]',
        '!!python/name:os.system ""',
    ],
)
def test_compose_loader_refuses_python_constructors(tmp_path, payload):
    """Compose custom tags never enable Python object construction."""
    marker = tmp_path / "executed"
    compose = tmp_path / "docker-compose.yaml"
    compose.write_text("services: " + payload.format(marker=marker) + "\n")
    with pytest.raises(ValueError, match="invalid task Compose YAML"):
        validate_compose_networks(compose)
    assert not marker.exists()


@pytest.mark.parametrize("capability", ["NET_ADMIN", "CAP_NET_ADMIN", "net_admin"])
def test_task_network_administration_is_admitted(tmp_path, capability):
    """Task firewall capability is admitted without a benchmark-name exception."""
    bundle(tmp_path, f"services:\n  main:\n    cap_add: [{capability}]\n")
    validate_task_compose(tmp_path)


@pytest.mark.parametrize("capability", ["NET_ADMIN", "CAP_NET_ADMIN", "net_admin"])
@pytest.mark.parametrize("networking", ["", "    networks: [world]\n"])
def test_egress_namespace_refuses_firewall_administration(
    tmp_path, capability, networking
):
    """Harbor protects main even when the task attaches it to a named bridge."""
    directory = bundle(
        tmp_path,
        f"services:\n  main:\n    cap_add: [{capability}]\n{networking}"
        "networks:\n  world: {}\n",
    )
    with pytest.raises(ValueError, match="NET_ADMIN.*egress sidecar"):
        validate_compose_networks(
            directory / "docker-compose.yaml", egress_controlled=True
        )


@pytest.mark.parametrize("isolated", [False, True])
def test_egress_policy_tracks_transitive_service_namespaces(tmp_path, isolated):
    """A task may administer a helper's own namespace, never a protected sibling's."""
    networking = "    networks: [world]\n" if isolated else ""
    directory = bundle(
        tmp_path,
        "services:\n  main: {}\n  world:\n    image: world:test\n"
        f"{networking}  middle:\n    network_mode: service:world\n"
        "  firewall:\n    network_mode: service:middle\n    cap_add: [NET_ADMIN]\n"
        "networks:\n  world: {}\n",
    )
    path = directory / "docker-compose.yaml"
    if isolated:
        assert validate_compose_networks(path, egress_controlled=True)
    else:
        with pytest.raises(ValueError, match="NET_ADMIN.*egress sidecar"):
            validate_compose_networks(path, egress_controlled=True)


@pytest.mark.parametrize("networking", ["", "    networks: [world]\n"])
def test_egress_policy_refuses_privileged_host_authority(tmp_path, networking):
    """An unrestricted grader can reach the firewall even from a helper namespace."""
    directory = bundle(
        tmp_path,
        "services:\n  main: {}\n  judge:\n    privileged: true\n"
        f"{networking}networks:\n  world: {{}}\n",
        "tests",
    )
    path = directory / "docker-compose.yaml"
    with pytest.raises(ValueError, match="privileged.*egress sidecar"):
        validate_compose_networks(path, egress_controlled=True, dedicated_verifier=True)
    assert validate_compose_networks(path, dedicated_verifier=True)


def test_restricted_verifier_retains_cgroup_and_stack_settings(tmp_path):
    """Verifier resource settings need no authority over the sidecar's firewall."""
    directory = bundle(
        tmp_path,
        "services:\n  judge:\n    privileged: false\n    cgroup: host\n"
        "    ulimits: {stack: {soft: -1, hard: -1}}\n",
        "tests",
    )
    assert validate_compose_networks(
        directory / "docker-compose.yaml",
        egress_controlled=True,
        dedicated_verifier=True,
    )


@pytest.mark.parametrize("role", ["environment", "tests"])
def test_resource_parser_applies_phase_egress_policy(tmp_path, role):
    """Resource parsing cannot admit firewall authority the runtime would refuse."""
    bundle(tmp_path, "services:\n  main:\n    cap_add: [NET_ADMIN]\n", role)
    (tmp_path / "task.toml").write_text(
        BASE + "[environment]\nnetwork_mode='no-network'\n"
        "[verifier]\nenvironment_mode='separate'\n"
        "[verifier.environment]\nnetwork_mode='no-network'\n"
    )
    with pytest.raises(ValueError, match="NET_ADMIN.*egress sidecar"):
        validate_task_compose(tmp_path)


@pytest.mark.parametrize(
    "environment_class",
    [GuardedDockerEnvironment, PinnedDockerEnvironment, SourceDockerEnvironment],
)
@pytest.mark.parametrize("role", ["environment", "tests", "steps/one/tests"])
@pytest.mark.parametrize("authority", ["cap_add: [NET_ADMIN]", "privileged: true"])
async def test_every_runtime_refuses_authority_under_egress(
    tmp_path, monkeypatch, environment_class, role, authority
):
    """Every Docker lane checks restricted root and step phases before startup."""
    from harbor.models.task.config import NetworkMode, NetworkPolicy

    from ge_core.harbor.image_build import TaskImageBuilder

    directory = tmp_path / role
    directory.mkdir(parents=True)
    (tmp_path / "task.toml").write_text(
        BASE + "[verifier]\nenvironment_mode='separate'\n[[steps]]\nname='one'\n"
    )
    (directory / "docker-compose.yaml").write_text(
        f"services:\n  main:\n    {authority}\n"
    )
    monkeypatch.setattr(
        DockerEnvironment, "_egress_control_kernel_support", staticmethod(lambda: True)
    )
    start = AsyncMock()
    build = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(TaskImageBuilder, "build", build)
    env = environment_class(
        environment_dir=directory,
        environment_name="egress",
        session_id="egress",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK),
    )
    with pytest.raises(ValueError, match="NET_ADMIN|privileged"):
        await env.start(False)
    start.assert_not_awaited()
    build.assert_not_awaited()


@pytest.mark.parametrize("role", ["tests", "steps/one/tests"])
@pytest.mark.parametrize("prebuilt", [False, True])
def test_only_resolved_dedicated_verifier_gets_full_privilege(tmp_path, role, prebuilt):
    """Harbor's resolved definition admits the complete judge sandbox settings."""
    from ge_core.harbor.compose_networks import dedicated_verifier_phases

    config = BASE + "[verifier]\nenvironment_mode='separate'\n"
    if prebuilt:
        config += "[verifier.environment]\ndocker_image='judge:test'\n"
    if role.startswith("steps/"):
        config += "[[steps]]\nname='one'\n"
        if prebuilt:
            config += "[steps.verifier.environment]\ndocker_image='step-judge:test'\n"
    (tmp_path / "task.toml").write_text(config)
    directory = tmp_path / role
    directory.mkdir(parents=True)
    compose = directory / "docker-compose.yaml"
    compose.write_text(
        "services:\n  sandbox:\n    image: judge:test\n    privileged: true\n"
        "    cgroup: host\n    ulimits: {stack: {soft: -1, hard: -1}}\n"
    )
    assert dedicated_verifier_phases(tmp_path) == {role}
    assert validate_compose_networks(compose, dedicated_verifier=True)
    validate_task_compose(tmp_path, allow_privileged_verifier=True)
    with pytest.raises(ValueError, match="privileged"):
        validate_compose_networks(compose)


@pytest.mark.parametrize("mode", ["shared", "separate"])
def test_shared_and_fallback_environments_never_get_verifier_privilege(tmp_path, mode):
    """A separate verifier falling back to the agent definition stays restricted."""
    from ge_core.harbor.compose_networks import dedicated_verifier_phases

    directory = bundle(tmp_path, UNSAFE_HOST_CONTROL["privileged"])
    (tmp_path / "task.toml").write_text(
        BASE + f"[verifier]\nenvironment_mode='{mode}'\n"
    )
    assert dedicated_verifier_phases(tmp_path) == set()
    with pytest.raises(ValueError, match="privileged"):
        validate_task_compose(tmp_path)
    assert directory.is_dir()


@pytest.mark.parametrize("stack", [-1, 0, 4096])
def test_dedicated_verifier_accepts_scalar_stack_ulimit(tmp_path, stack):
    """Valid scalar stack limits remain supported by the dedicated verifier."""
    directory = bundle(
        tmp_path, f"services:\n  judge:\n    ulimits: {{stack: {stack}}}\n", "tests"
    )
    assert validate_compose_networks(
        directory / "docker-compose.yaml", dedicated_verifier=True
    )


@pytest.mark.parametrize(
    "stack", ["true", "-2", "'4096'"], ids=["boolean", "negative", "string"]
)
def test_dedicated_verifier_refuses_invalid_scalar_stack_ulimit(tmp_path, stack):
    """Scalar stack limits still require integers of at least negative one."""
    directory = bundle(
        tmp_path, f"services:\n  judge:\n    ulimits: {{stack: {stack}}}\n", "tests"
    )
    with pytest.raises(ValueError, match="stack ulimits"):
        validate_compose_networks(
            directory / "docker-compose.yaml", dedicated_verifier=True
        )


@pytest.mark.parametrize(
    "setting",
    [
        "privileged: 'true'",
        "privileged: 1",
        "cgroup: private",
        "cgroup: true",
        "ulimits: {stack: {soft: true, hard: -1}}",
        "ulimits: {nofile: -1}",
        "ulimits: {stack: {soft: 10, hard: 1}}",
        "ulimits: {stack: {soft: -2, hard: -1}}",
    ],
)
def test_malformed_verifier_sandbox_settings_are_refused(tmp_path, setting):
    """The dedicated verifier profile permits only validated sandbox settings."""
    directory = bundle(tmp_path, f"services:\n  judge:\n    {setting}\n", "tests")
    with pytest.raises(ValueError, match="task Compose"):
        validate_compose_networks(
            directory / "docker-compose.yaml", dedicated_verifier=True
        )


@pytest.mark.parametrize(
    "environment_class",
    [GuardedDockerEnvironment, PinnedDockerEnvironment, SourceDockerEnvironment],
)
@pytest.mark.parametrize("role", ["environment", "tests", "steps/one/tests"])
async def test_every_docker_runtime_applies_resolved_verifier_policy(
    tmp_path, monkeypatch, environment_class, role
):
    """All Docker paths admit a dedicated verifier and refuse a privileged agent."""
    from test_image_sources import source_task

    from ge_core.harbor.image_build import TaskImageBuilder

    root = source_task(tmp_path / "task")
    if role.startswith("steps/"):
        with (root / "task.toml").open("a") as config:
            config.write(
                '\n[[steps]]\nname="one"\n[steps.verifier.environment]\ncpus=2\n'
            )
        (root / role).mkdir(parents=True)
        (root / role / "Dockerfile").write_text("FROM alpine:3.22\n")
    directory = root / role
    (directory / "docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n    privileged: true\n"
        "    cgroup: host\n    ulimits: {stack: {soft: -1, hard: -1}}\n"
    )
    start = AsyncMock()
    build = AsyncMock(return_value={"main": "built:judge"})
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(TaskImageBuilder, "build", build)
    trial = TrialPaths(tmp_path / "trial")
    trial.trial_dir.mkdir()
    env = environment_class(
        environment_dir=directory,
        environment_name="policy",
        session_id="policy",
        trial_paths=trial,
        task_env_config=EnvironmentConfig(
            docker_image=None
            if environment_class is SourceDockerEnvironment
            else "judge:test"
        ),
    )
    if role == "environment":
        with pytest.raises(ValueError, match="privileged"):
            await env.start(False)
        start.assert_not_awaited()
        build.assert_not_awaited()
        return
    try:
        await env.start(False)
        start.assert_awaited_once_with(False)
        if environment_class is SourceDockerEnvironment:
            build.assert_awaited_once()
            assert env._source_overlay in env._docker_compose_paths
    finally:
        if environment_class is SourceDockerEnvironment and env._source_builder:
            await env._source_builder.close()


@pytest.mark.parametrize("role", ["environment", "tests"])
async def test_source_build_rechecks_authored_compose_after_build(
    tmp_path, monkeypatch, role
):
    """Changes to live authored Compose during a build cannot reach Docker startup."""
    from test_image_sources import source_task

    from ge_core.harbor.image_build import TaskImageBuilder

    root = source_task(tmp_path / "task")
    directory = root / role
    compose = directory / "docker-compose.yaml"
    compose.write_text("services:\n  main:\n    build: .\n")

    async def change_authored_compose(builder, timeout):
        """Model a live task-file change while the asynchronous builder runs."""
        compose.write_text(UNSAFE_BIND_MOUNTS["docker_socket"])
        return {"main": "built:task"}

    start, stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(TaskImageBuilder, "build", change_authored_compose)
    monkeypatch.setattr(DockerEnvironment, "start", start)
    monkeypatch.setattr(DockerEnvironment, "stop", stop)
    env = environment(tmp_path, directory)
    with pytest.raises(ValueError, match="escapes its task directory"):
        await env.start(False)
    start.assert_not_awaited()
    stop.assert_awaited_once_with(delete=True)
    assert env._source_builder is None
    assert env._source_overlay is None


@pytest.mark.parametrize(
    "environment_class", [GuardedDockerEnvironment, PinnedDockerEnvironment]
)
async def test_prebuilt_guard_retains_host_mount_refusal(
    tmp_path, monkeypatch, environment_class
):
    """Closing the prebuilt bypass retains the shared authored-file mount rules."""
    directory = bundle(tmp_path, APEX_COMPOSE)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = environment_class(
        environment_dir=directory,
        environment_name="mount",
        session_id="mount",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="prebuilt:test"),
    )
    with pytest.raises(ValueError, match="escapes its task directory"):
        await env.start(False)
    start.assert_not_awaited()


@pytest.mark.parametrize(
    "environment_class",
    [GuardedDockerEnvironment, PinnedDockerEnvironment, SourceDockerEnvironment],
)
async def test_shared_verifier_directory_does_not_confer_privilege(
    tmp_path, monkeypatch, environment_class
):
    """A tests directory and judge service cannot grant a shared verifier privilege."""
    directory = bundle(
        tmp_path, UNSAFE_HOST_CONTROL["privileged"].replace("main:", "judge:"), "tests"
    )
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = environment_class(
        environment_dir=directory,
        environment_name="shared",
        session_id="shared",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    with pytest.raises(ValueError, match="privileged"):
        await env.start(False)
    start.assert_not_awaited()
