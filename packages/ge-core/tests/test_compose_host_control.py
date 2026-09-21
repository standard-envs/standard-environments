"""Task Compose must stay unprivileged, off host namespaces, and inside its own dir.

APEX_COMPOSE below is the real converted fixture at
.ge-data/bundles/sha256-12e7cdc1ef63979a121db0bdc74c0cba26313b801b5f25b8fc9037692c3e5112/
environment/docker-compose.yaml, trimmed of unrelated services.
"""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths
from test_aws_resources import BASE

from ge_core.aws_batch.resources import task_resources
from ge_core.harbor.source_environment import SourceDockerEnvironment

UNSAFE_HOST_CONTROL = {
    "privileged": "services:\n  main:\n    privileged: true\n",
    "cap_add": "services:\n  main:\n    cap_add: [NET_ADMIN]\n",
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
}

SAFE_COMPOSE = {
    "named_volume": "services:\n  main:\n    volumes: ['agent-app:/app']\n"
    "volumes:\n  agent-app: {}\n",
    "tmpfs": "services:\n  main:\n    tmpfs: ['/tmp/scratch:rw,size=2g']\n",
    "relative_in_directory": "services:\n  main:\n    volumes: ['./data:/data']\n",
    "context_dir": "services:\n  main:\n    volumes: ['${CONTEXT_DIR}/data:/data']\n",
}

# The localstack sidecar's real socket mount, from the sha256-12e7cdc1e... bundle
# cited above; `driver: bridge` and per-service `aliases` dropped since ticket
# 454's network check already refuses both (pre-existing, out of scope here).
APEX_COMPOSE = """services:
  main:
    image: apex-swe-main:0.1.0
    networks: &id001 [demo-network]
    volumes:
    - agent-app:/app
    - task-config:/config
  localstack:
    image: apex-swe-localstack:4.0.3
    environment:
    - SERVICES=s3
    networks: [demo-network]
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
  demo-network: {}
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
    with pytest.raises(ValueError, match="bypasses container isolation"):
        task_resources(tmp_path)


@pytest.mark.parametrize(
    "compose", UNSAFE_BIND_MOUNTS.values(), ids=list(UNSAFE_BIND_MOUNTS)
)
def test_bind_mount_escape_refused_at_admission(tmp_path, compose):
    bundle(tmp_path, compose)
    with pytest.raises(ValueError, match="escapes its task directory"):
        task_resources(tmp_path)


@pytest.mark.parametrize("compose", SAFE_COMPOSE.values(), ids=list(SAFE_COMPOSE))
def test_safe_compose_admitted(tmp_path, compose):
    bundle(tmp_path, compose)
    task_resources(tmp_path)


@pytest.mark.parametrize(
    "compose", UNSAFE_HOST_CONTROL.values(), ids=list(UNSAFE_HOST_CONTROL)
)
async def test_host_control_key_refused_at_start(tmp_path, monkeypatch, compose):
    directory = bundle(tmp_path, compose)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    with pytest.raises(ValueError, match="bypasses container isolation"):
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
