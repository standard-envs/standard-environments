"""Task Compose may use bridge-safe networking, never a path to the metadata server.
ALLOWED fixtures are published Compose files (CAS blob named), minus healthchecks."""

from unittest.mock import AsyncMock

import pytest
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy
from harbor.models.trial.paths import TrialPaths
from test_task_resources import BASE

from ge_core.harbor.compose_networks import (
    _check_namespace_chains,
    egress_controlled_phases,
    resolved_bounded_compose,
    validate_compose_networks,
)
from ge_core.harbor.source_environment import SourceDockerEnvironment
from ge_core.task_resources import compose_demand

# dealbench-100-suite, sha256:479edc1e...: an empty network plus an internal one.
DEALBENCH = """services:
  main:
    image: dealbench-100-suite-dealbench-075:0.1.0
    depends_on:
      world:
        condition: service_healthy
    environment:
      DEALBENCH_MCP_BASE: http://world:8765/mcp
    networks: [agent-egress, dealbench]
  world:
    image: dealbench-100-suite-dealbench-075-world:0.1.0
    networks: [dealbench]
    volumes:
      - dealbench-evidence:/var/lib/dealbench-evidence
networks:
  agent-egress: {}
  dealbench:
    internal: true
volumes:
  dealbench-evidence:
"""

# sop-bench, sha256:c0d6ea36...: `internal: false`.
SOP_BENCH = """services:
  main:
    build:
      context: ${CONTEXT_DIR}
      dockerfile: Dockerfile
    image: ${MAIN_IMAGE_NAME}
    command: [ "sh", "-c", "sleep infinity" ]
    volumes:
      - ${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}
      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}
    networks:
      - internal
    depends_on:
      - tools
    deploy:
      resources:
        limits:
          cpus: ${CPUS}
          memory: ${MEMORY}

  tools:
    image: sopbench-tools-traffic-spoofing-detection:0.1.0
    networks:
      - internal

networks:
  internal:
    internal: false
"""

# dolphinbench, sha256:404d5023...: two internal networks beside `default`.
DOLPHINBENCH = """services:
  main:
    depends_on:
      tools:
        condition: service_healthy
      memory:
        condition: service_healthy
    networks: [default, membridge]
  tools:
    image: dolphinbench-tools:0.1.0
    restart: "no"
    volumes:
      - ${CONTEXT_DIR}/tools-data:/data:ro
  memory-db:
    image: dolphinbench-mem0-db-morgan:1.1.0
    restart: "no"
    networks: [membackend]
  memory:
    image: dolphinbench-mem0-mcp:1.1.0
    restart: "no"
    environment:
      DOLPHINBENCH_MEM0_USER: morgan
      MEMORY_QDRANT_HOST: memory-db
    networks: [membridge, membackend]
    depends_on:
      memory-db:
        condition: service_healthy
networks:
  membridge:
    internal: true
  membackend:
    internal: true
"""

# apex-swe, sha256:6164ca6b...: `driver: bridge` and aliases, minus the localstack
# service whose Docker socket mount stays refused (ticket 456).
APEX_SWE = """services:
  main:
    image: apex-swe-env:0.1.0
    command:
    - sh
    - -c
    - sleep infinity
    networks: &id001
      demo-network:
        aliases:
        - client
    volumes:
    - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}
    - agent-app:/app
    - task-config:/config
    - ${CONTEXT_DIR}/workspace:/task-workspace:ro
    tmpfs:
    - /tmp/postgres-data:rw,size=2g
    ports:
    - '5432'
  plane-api:
    image: apex-swe-plane-api:0.1.0
    restart: unless-stopped
    ports:
    - '8000'
    networks:
      demo-network:
        aliases:
        - plane-api
    env_file:
    - ${CONTEXT_DIR}/shared/config/plane/.env.lightweight
    volumes:
    - task-config:/config
    - ${CONTEXT_DIR}/data:/data
    labels:
    - group=plane
    - category=backend
  collector:
    build:
      context: ${CONTEXT_DIR}/collector
      dockerfile: Dockerfile
    volumes:
    - agent-app:/agent-app:ro
    - task-config:/config:ro
    networks: *id001
volumes:
  task-config: null
  agent-app: {}
networks:
  demo-network:
    driver: bridge
"""

# terminal-bench-4 nextjs-performance (task fe69a3ad), sha256:e79a0a92...
TB4_NEXTJS_PERFORMANCE = """services:
  main:
    environment:
      WAREHOUSE_API_URL: http://127.0.0.1:4100
      AUDIT_URL: http://127.0.0.1:4101
    depends_on:
      warehouse-api:
        condition: service_healthy
    network_mode: "service:warehouse-api"

  warehouse-api:
    build:
      context: .
      dockerfile: Dockerfile.api
    expose:
      - "4100"
      - "4101"
"""

# arc-crm-6 verifier (tests/), sha256:d8031e63...: no network, only narrowing keys.
ARC_CRM_VERIFIER = """services:
  main:
    network_mode: none
    pids_limit: 256
    security_opt: ["no-new-privileges:true"]
    cap_drop: [NET_RAW]
"""

# arc-crm-6 agent side, sha256:c53dafd5...: an internal network and narrowing keys.
ARC_CRM_ENVIRONMENT = """services:
  main:
    image: arc-crm-6-arc-crm-004:0.1.0
    depends_on:
      world:
        condition: service_healthy
    networks: [arc-internal]
    pids_limit: 256
    security_opt: ["no-new-privileges:true"]
    cap_drop: [NET_RAW]
  world:
    image: arc-crm-6-arc-crm-004-world:0.1.0
    cpus: 0.5
    mem_limit: 512m
    pids_limit: 128
    security_opt: ["no-new-privileges:true"]
    cap_drop: [ALL]
    volumes:
      - world-state:/state
      - arc-control:/run/arc-control
    networks: [arc-internal]
networks:
  arc-internal:
    internal: true
volumes:
  world-state: {}
  arc-control: {}
"""

# rh-swe-bench, sha256:c8b98161...: blackholes the hosts serving the hidden fix.
RH_SWE_EXTRA_HOSTS = """services:
  main:
    extra_hosts:
      - "pypi.org:0.0.0.0"
      - "pypi.python.org:0.0.0.0"
      - "files.pythonhosted.org:0.0.0.0"
      - "github.com:0.0.0.0"
      - "api.github.com:0.0.0.0"
      - "raw.githubusercontent.com:0.0.0.0"
      - "codeload.github.com:0.0.0.0"
      - "objects.githubusercontent.com:0.0.0.0"
"""

# terminal-bench-science, sha256:cebf0d67...: drops ALL, restores three defaults.
TB_SCIENCE_EVALUATOR = """services:
  public-evaluator:
    build:
      context: ${CONTEXT_DIR}/public_evaluator
    command: ["python", "/srv/server.py"]
    init: true
    expose:
      - "8080"
    pids_limit: 128
    read_only: true
    tmpfs:
      - /tmp:rw,noexec,nosuid,size=128m
    cap_drop:
      - ALL
    cap_add:
      - KILL
      - SETGID
      - SETUID
    security_opt:
      - no-new-privileges:true
"""

ALLOWED = {
    "dealbench": ("environment", DEALBENCH),
    "sop_bench": ("environment", SOP_BENCH),
    "dolphinbench": ("environment", DOLPHINBENCH),
    "apex_swe": ("environment", APEX_SWE),
    "tb4_nextjs_performance": ("environment", TB4_NEXTJS_PERFORMANCE),
    "arc_crm_verifier": ("tests", ARC_CRM_VERIFIER),
    "arc_crm_environment": ("environment", ARC_CRM_ENVIRONMENT),
    "rh_swe_extra_hosts": ("environment", RH_SWE_EXTRA_HOSTS),
    "tb_science_evaluator": ("environment", TB_SCIENCE_EVALUATOR),
    "extra_hosts_map": ("environment", "services:\n  main:\n    extra_hosts:\n"
                        "      pypi.org: 0.0.0.0\n      github.com: '::'\n"),
    "service_mode_chain": ("environment", "services:\n  main:\n"
                           "    network_mode: service:proxy\n  proxy:\n"
                           "    network_mode: service:api\n  api:\n"
                           "    networks: [app]\nnetworks:\n  app:\n"
                           "    driver: bridge\n    attachable: true\n"
                           "    labels: {owner: task}\n"),
}  # fmt: skip


def _network(definition: str) -> str:
    """One service on a network `net` with this definition body."""
    return f"services:\n  main:\n    networks: [net]\nnetworks:\n  net:\n{definition}"


def _hosts(entry: str) -> str:
    """`main` with one extra_hosts list entry."""
    return f"services:\n  main:\n    extra_hosts: ['{entry}']\n"


# Each is refused because it can reach the token, another namespace, or the host.
REFUSED = {
    "mode_host": "services:\n  main:\n    network_mode: host\n",
    "mode_container_runner": "services:\n  main:\n"
    "    network_mode: container:ge-runner\n",
    "mode_default_bridge": "services:\n  main:\n    network_mode: bridge\n",
    "mode_variable": "services:\n  main:\n    network_mode: ${MODE:-host}\n",
    "mode_service_outside_the_file": "services:\n  main:\n"
    "    network_mode: service:harbor-docker-egress-control-sidecar\n",
    "mode_service_itself": "services:\n  main:\n    network_mode: service:main\n",
    # Review (Sonnet, 4a4b48536): Compose refuses this cycle, so it could never start.
    "mode_service_cycle": "services:\n  main:\n    network_mode: service:proxy\n"
    "  proxy:\n    network_mode: service:main\n",
    # Review (Codex, PR 659): Compose or Docker refuses each beside a network_mode.
    "mode_service_with_networks": "services:\n  main:\n"
    "    network_mode: service:api\n    networks: [app]\n  api: {}\n"
    "networks:\n  app: {}\n",
    "mode_none_with_networks": "services:\n  main:\n    network_mode: none\n"
    "    networks: [app]\nnetworks:\n  app: {}\n",
    "mode_service_with_ports": "services:\n  main:\n"
    "    network_mode: service:api\n    ports: ['8080']\n  api: {}\n",
    "mode_service_with_expose": "services:\n  main:\n"
    "    network_mode: service:api\n    expose: ['8080']\n  api: {}\n",
    "mode_service_with_hostname": "services:\n  main:\n"
    "    network_mode: service:api\n    hostname: web\n  api: {}\n",
    "mode_service_with_extra_hosts": "services:\n  main:\n"
    "    network_mode: service:api\n    extra_hosts: ['a:10.0.0.1']\n  api: {}\n",
    "network_external": _network("    external: true\n"),
    "network_named_host": _network("    name: host\n"),
    "network_macvlan": _network("    driver: macvlan\n"),
    "network_ipvlan": _network("    driver: ipvlan\n"),
    "network_host_driver": _network("    driver: host\n"),
    "network_driver_opts": _network(
        "    driver_opts:\n      com.docker.network.bridge.gateway_mode_ipv4: routed\n"
    ),
    "network_ipam": _network(
        "    ipam:\n      config:\n        - subnet: 169.254.169.0/24\n"
    ),
    "network_ipv6": _network("    enable_ipv6: true\n"),
    "network_internal_not_a_bool": _network("    internal: 'false'\n"),
    "attachment_ipv4_address": "services:\n  main:\n    networks:\n"
    "      net: {ipv4_address: 172.30.0.9}\nnetworks:\n  net: {}\n",
    "attachment_link_local_ip": "services:\n  main:\n    networks:\n"
    "      net: {link_local_ips: [169.254.169.254]}\nnetworks:\n  net: {}\n",
    "attachment_alias_not_a_list": "services:\n  main:\n    networks:\n"
    "      net: {aliases: client}\nnetworks:\n  net: {}\n",
    "hosts_metadata_address": _hosts("api:169.254.169.254"),
    "hosts_link_local": _hosts("api:169.254.10.1"),
    "hosts_ipv6_link_local": _hosts("api=fe80::1"),
    "hosts_gcp_ipv6_metadata": _hosts("api=[fd20:ce::254]"),
    "hosts_ipv4_mapped_metadata": _hosts("api=::ffff:169.254.169.254"),
    "hosts_metadata_name": _hosts("metadata.google.internal:10.0.0.1"),
    "hosts_metadata_short_name": _hosts("Metadata.:10.0.0.1"),
    "hosts_host_gateway": _hosts("api:host-gateway"),
    "hosts_variable": _hosts("api:${METADATA_IP}"),
    "hosts_map_metadata": "services:\n  main:\n    extra_hosts:\n"
    "      api: [10.0.0.1, 169.254.169.254]\n",
    "cap_add_sys_ptrace": "services:\n  main:\n    cap_add: [SYS_PTRACE]\n",
    "cap_add_sys_admin_prefixed": "services:\n  main:\n    cap_add: [cap_sys_admin]\n",
    "cap_add_all": "services:\n  main:\n    cap_add: [ALL]\n",
    "security_opt_seccomp": "services:\n  main:\n"
    "    security_opt: [seccomp:unconfined]\n",
    "security_opt_apparmor": "services:\n  main:\n"
    "    security_opt: ['apparmor=unconfined']\n",
    "security_opt_label": "services:\n  main:\n    security_opt: ['label:disable']\n",
    # Review (Sonnet, 8b8a44c0b): an unhashable entry crashed with TypeError.
    "security_opt_map_entry": "services:\n  main:\n    security_opt: [{a: 1}]\n",
    "security_opt_list_entry": "services:\n  main:\n    security_opt: [[a]]\n",
    "hosts_map_without_address": "services:\n  main:\n"
    "    extra_hosts:\n      pypi.org:\n",
    "read_only_not_a_bool": "services:\n  main:\n    read_only: 'yes'\n",
    "devices": "services:\n  main:\n    devices: ['/dev/sda:/dev/sda']\n",
    "pid_host": "services:\n  main:\n    pid: host\n",
    "ipc_host": "services:\n  main:\n    ipc: host\n",
    "userns_host": "services:\n  main:\n    userns_mode: host\n",
    "cgroup_host": "services:\n  main:\n    cgroup: host\n",
    "docker_socket": "services:\n  main:\n"
    "    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n",
    # frontier-cs-algorithm's go-judge verifier, sha256:e652b1a4...
    "frontier_cs_privileged_verifier": """services:
  judge:
    image: "frontier-cs-algorithm-judge:0.1.0"
    privileged: true
    cgroup: host
    shm_size: "4g"
    ulimits:
      stack:
        soft: -1
        hard: -1
    volumes:
      - ./problem_data:/app/problems/140:ro
      - /app/data
""",
}


def bundle(tmp_path, compose, role="environment"):
    """A task at *tmp_path* whose *role* phase ships *compose*."""
    (tmp_path / "task.toml").write_text(
        BASE + "[environment]\ndocker_image='task:test'\n"
    )
    directory = tmp_path / role
    directory.mkdir()
    (directory / "docker-compose.yaml").write_text(compose)
    return directory


@pytest.mark.parametrize(("role", "compose"), ALLOWED.values(), ids=list(ALLOWED))
def test_bridge_safe_compose_is_admitted(tmp_path, role, compose):
    """Each published bridge-safe form passes the runtime's check."""
    directory = bundle(tmp_path, compose, role)
    assert validate_compose_networks(directory / "docker-compose.yaml") is not None


# sop-bench is left out: `cpus: ${CPUS}` is a Harbor variable sizing cannot resolve.
@pytest.mark.parametrize(
    "name", ["dealbench", "dolphinbench", "apex_swe", "arc_crm_verifier"]
)
def test_bridge_safe_compose_sizes_for_a_vm_lane(name):
    """VM-lane sizing reads the same files without refusing them; none sets a limit,
    so the runtime's unlimited sidecars add nothing to the task's own ask."""
    _role, compose = ALLOWED[name]
    document = resolved_bounded_compose(compose, name="docker-compose.yaml")
    cpus, memory = compose_demand(document, 2, 4096, unlimited=(0.0, 0))
    assert cpus == 2
    assert memory == 4096


def test_a_limited_sidecar_adds_its_own_cpus_and_memory():
    """A 10-CPU, 16 GiB sidecar beside a 2-CPU, 4 GiB main needs 12 CPUs and 20 GiB,
    each counted and checked on its own."""
    limited = DEALBENCH.replace(
        "    networks: [dealbench]\n",
        "    networks: [dealbench]\n    cpus: 10\n    mem_limit: 16g\n",
    )
    document = resolved_bounded_compose(limited, name="docker-compose.yaml")
    cpus, memory = compose_demand(document, 2, 4096, unlimited=(0.0, 0))
    assert cpus == 12
    assert memory == 4096 + 16384


@pytest.mark.parametrize("name", ["tb4_nextjs_performance", "dealbench"])
async def test_bridge_safe_compose_reaches_harbor_start(tmp_path, monkeypatch, name):
    """GE's Harbor environment hands an allowed file on to Docker start."""
    directory = bundle(tmp_path, ALLOWED[name][1])
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="bridge-safe",
        session_id="bridge-safe",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    await env.start(False)
    start.assert_awaited_once_with(False)


@pytest.mark.parametrize("compose", REFUSED.values(), ids=list(REFUSED))
@pytest.mark.parametrize("role", ["environment", "tests"])
def test_a_path_to_the_host_or_metadata_is_refused(tmp_path, compose, role):
    """Every refused form is refused in either phase."""
    directory = bundle(tmp_path, compose, role)
    with pytest.raises(ValueError, match="task Compose"):
        validate_compose_networks(directory / "docker-compose.yaml")


@pytest.mark.parametrize("compose", REFUSED.values(), ids=list(REFUSED))
async def test_a_refused_compose_never_reaches_harbor_start(
    tmp_path, monkeypatch, compose
):
    """A refused file never reaches Docker start."""
    directory = bundle(tmp_path, compose)
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="refused",
        session_id="refused",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
    )
    with pytest.raises(ValueError, match="task Compose"):
        await env.start(False)
    start.assert_not_awaited()


def test_an_exposed_service_the_egress_sidecar_joins_is_refused(tmp_path):
    """Review (Codex, PR 659): under allowlist Harbor moves warehouse-api into the
    sidecar's namespace and Docker refuses its `expose` (seen live on fe69a3ad)."""
    path = bundle(tmp_path, TB4_NEXTJS_PERFORMANCE) / "docker-compose.yaml"
    with pytest.raises(ValueError, match="'warehouse-api' cannot keep expose"):
        validate_compose_networks(path, egress_controlled=True)
    assert validate_compose_networks(path) is not None


@pytest.mark.parametrize(
    ("toml", "phases"),
    [
        ("[environment]\nnetwork_mode='allowlist'\nallowed_hosts=['a.example']\n"
         "[verifier]\nenvironment_mode='separate'\n"
         "[verifier.environment]\nnetwork_mode='no-network'\n",
         {"environment", "tests"}),
        ("[environment]\nnetwork_mode='public'\n", set()),
        ("[agent]\nnetwork_mode='no-network'\n", {"environment"}),
        ("[environment]\nnetwork_mode='no-network'\n"
         "[verifier]\nenvironment_mode='separate'\n"
         "[verifier.environment]\nnetwork_mode='public'\n", {"environment"}),
        ("[environment]\nnetwork_mode='public'\n"
         "[agent]\nnetwork_mode='public'\nblocked_hosts=['huggingface.co']\n",
         {"environment"}),
        ("[environment]\nnetwork_mode='public'\nblocked_hosts=[]\n"
         "[agent]\nnetwork_mode='public'\nblocked_hosts=[]\n",
         set()),
        ("[environment]\nnetwork_mode='public'\n"
         "[verifier]\nenvironment_mode='separate'\n"
         "[verifier.environment]\nnetwork_mode='public'\nblocked_hosts=['huggingface.co']\n",
         {"tests"}),
    ],
)  # fmt: skip
def test_egress_controlled_phases_follow_harbors_network_plan(tmp_path, toml, phases):
    """A phase gets the sidecar when any policy Harbor starts it with is not public."""
    (tmp_path / "task.toml").write_text(BASE + toml)
    (tmp_path / "tests").mkdir()  # a separate verifier builds from its own Dockerfile
    (tmp_path / "tests" / "Dockerfile").write_text("FROM alpine:3.22\n")
    assert egress_controlled_phases(tmp_path) == phases


@pytest.mark.parametrize(
    "service",
    [
        "cap_add: [NET_ADMIN]",
        "cap_add: [NET_RAW]",
        "cap_add: [ALL]",
        "privileged: true",
    ],
    ids=["net-admin", "net-raw", "all", "priv"],
)
def test_a_separate_step_verifier_answers_for_its_own_tests_folder(tmp_path, service):
    """A step verifier built from steps/<name>/tests carries that step's network."""
    from ge_core.harbor.task_compose import validate_task_compose

    (tmp_path / "task.toml").write_text(
        BASE + "[[steps]]\nname='one'\n"
        "[steps.verifier]\nenvironment_mode='separate'\n"
        "[steps.verifier.environment]\nnetwork_mode='no-network'\n"
    )
    tests = tmp_path / "steps" / "one" / "tests"
    tests.mkdir(parents=True)
    (tests / "Dockerfile").write_text("FROM alpine:3.22\n")
    (tests / "docker-compose.yaml").write_text(f"services:\n  main:\n    {service}\n")
    assert egress_controlled_phases(tmp_path) == {"steps/one/tests"}
    with pytest.raises(ValueError, match="egress sidecar"):
        validate_task_compose(tmp_path)


async def test_runtime_refuses_an_exposed_service_under_egress(tmp_path, monkeypatch):
    """The runtime applies the same rule with the policy Harbor gives it."""
    directory = bundle(tmp_path, TB4_NEXTJS_PERFORMANCE)
    monkeypatch.setattr(
        DockerEnvironment, "_egress_control_kernel_support", staticmethod(lambda: True)
    )
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="egress",
        session_id="egress",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        network_policy=NetworkPolicy(
            network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["a.example"]
        ),
    )
    with pytest.raises(ValueError, match="egress sidecar"):
        await env.start(False)
    start.assert_not_awaited()


async def test_egress_rule_skips_a_compose_file_harbor_never_loads(
    tmp_path, monkeypatch
):
    """Review (Codex, PR 659): Harbor loads docker-compose.yaml, not .yml, so the
    runtime and admission both leave the sidecar rule off a .yml file."""
    directory = bundle(tmp_path, "services:\n  main: {}\n")
    (directory / "docker-compose.yml").write_text(TB4_NEXTJS_PERFORMANCE)
    monkeypatch.setattr(
        DockerEnvironment, "_egress_control_kernel_support", staticmethod(lambda: True)
    )
    start = AsyncMock()
    monkeypatch.setattr(DockerEnvironment, "start", start)
    env = SourceDockerEnvironment(
        environment_dir=directory,
        environment_name="egress",
        session_id="egress",
        trial_paths=TrialPaths(tmp_path / "trial"),
        task_env_config=EnvironmentConfig(),
        network_policy=NetworkPolicy(
            network_mode=NetworkMode.ALLOWLIST, allowed_hosts=["a.example"]
        ),
    )
    await env.start(False)
    start.assert_awaited_once_with(False)


def test_a_long_namespace_chain_is_walked_once():
    """Review (Codex security, PR 659): the walk restarted at every service, so an
    uploaded 8,000-service chain cost 32 million hops on the API's event loop."""

    class Counted(dict):
        """A service map that counts its lookups."""

        reads = 0

        def __getitem__(self, key):
            """Count, then answer."""
            Counted.reads += 1
            return super().__getitem__(key)

    size = 4000
    services = Counted(
        {f"s{i}": {"network_mode": f"service:s{i + 1}"} for i in range(size)}
    )
    services[f"s{size}"] = {"network_mode": "none"}
    _check_namespace_chains(services)
    assert Counted.reads <= size + 1


@pytest.mark.parametrize(
    ("compose", "key"),
    [
        (RH_SWE_EXTRA_HOSTS, "extra_hosts"),
        ("services:\n  main: {}\n  api:\n    hostname: api\n", "hostname"),
    ],
)
def test_the_egress_sidecar_also_refuses_hostname_and_extra_hosts(
    tmp_path, compose, key
):
    """Review (Codex, PR 659): rh-swe-bench's extra_hosts under allowlist failed
    live with `custom host-to-IP mapping and the network mode`."""
    path = bundle(tmp_path, compose) / "docker-compose.yaml"
    with pytest.raises(ValueError, match=f"cannot keep {key} under the egress"):
        validate_compose_networks(path, egress_controlled=True)
    assert validate_compose_networks(path) is not None


def test_aliases_that_expand_past_the_node_cap_are_refused_before_any_scan(tmp_path):
    """Review (Codex security, PR 659): 8,000 services aliasing one 8,000-key map
    cost 64 million key visits on the upload path from a 192 KB file."""
    shared = "".join(f"    x-k{i}: 1\n" for i in range(1500))
    services = "".join(f"  s{i}: *shared\n" for i in range(1500))
    path = tmp_path / "docker-compose.yaml"
    path.write_text(f"x-shared: &shared\n{shared}services:\n{services}")
    with pytest.raises(ValueError, match="expands past 20000 nodes"):
        validate_compose_networks(path)


def test_aliased_scalars_that_expand_past_the_file_cap_are_refused(tmp_path):
    """Review (Codex security, PR 659): 6,000 services aliasing one map with a 1.9 MB
    `extra_hosts` entry stayed under the node cap and took 13 s to check."""
    shared = f"  extra_hosts: ['{'h' * 4000}:10.0.0.1']\n"
    services = "".join(f"  s{i}: *shared\n" for i in range(1000))
    path = tmp_path / "docker-compose.yaml"
    path.write_text(f"x-shared: &shared\n{shared}services:\n{services}")
    with pytest.raises(ValueError, match="expands past 2097152 characters"):
        validate_compose_networks(path)


@pytest.mark.parametrize(
    "value",
    ["!!binary aGhoaA==", "!!set {a: null}", "!!omap [a: 1]", "!!pairs [a: 1]"],
)
def test_yaml_values_compose_has_no_type_for_are_refused(tmp_path, value):
    """Review (Codex, PR 659): bytes, then sets, slipped past the alias caps because
    the size count read only strings; nothing but Compose's own types now loads."""
    path = tmp_path / "docker-compose.yaml"
    path.write_text(f"services:\n  main:\n    image: a:1\n    env_file: {value}\n")
    with pytest.raises(ValueError, match="holds a value Compose has no type for"):
        validate_compose_networks(path)


def test_a_yaml_timestamp_still_loads(tmp_path):
    """An unquoted date is a scalar Compose reads as a string."""
    path = tmp_path / "docker-compose.yaml"
    path.write_text(
        "services:\n  main:\n    image: a:1\n    labels: {built: 2026-10-03}\n"
    )
    assert validate_compose_networks(path) is not None


def test_a_malformed_step_list_resolves_no_network_plan(tmp_path, monkeypatch):
    """A step name outside the steps directory is refused before any plan resolves."""
    from ge_core.harbor import compose_networks

    calls = []
    monkeypatch.setattr(
        compose_networks, "resolve_trial_network_plan", lambda *a, **k: calls.append(a)
    )
    (tmp_path / "task.toml").write_text(
        '[task]\nname = "a/b"\n[[steps]]\nname = ".."\n'
    )
    assert egress_controlled_phases(tmp_path) == set()
    assert calls == []


def test_a_task_past_256_steps_resolves_each_steps_network_plan(tmp_path):
    """A 257-step task resolves its last step's network plan instead of refusing."""
    steps = "".join(f"[[steps]]\nname = 's{i}'\n" for i in range(256))
    (tmp_path / "task.toml").write_text(
        BASE + steps + "[[steps]]\nname='s256'\n"
        "[steps.verifier]\nenvironment_mode='separate'\n"
        "[steps.verifier.environment]\nnetwork_mode='no-network'\n"
    )
    tests = tmp_path / "steps" / "s256" / "tests"
    tests.mkdir(parents=True)
    (tests / "Dockerfile").write_text("FROM alpine:3.22\n")
    assert egress_controlled_phases(tmp_path) == {"steps/s256/tests"}


@pytest.mark.parametrize(
    "entry",
    [
        '["foo\\n169.254.169.254 metadata.google.internal:1.1.1.1"]',
        '{"foo\\n169.254.169.254 metadata.google.internal": 1.1.1.1}',
        '["x metadata.google.internal:1.1.1.1"]',
        '["foo\\tbar=1.1.1.1"]',
        '[":1.1.1.1"]',
    ],
)
def test_an_extra_host_must_be_a_plain_hostname(tmp_path, entry):
    """Review (Codex, PR 659): Docker wrote a newline in the host straight into
    /etc/hosts, so one entry added a `169.254.169.254 metadata.google.internal` line
    (reproduced with `docker run --add-host`)."""
    path = tmp_path / "docker-compose.yaml"
    path.write_text(f"services:\n  main:\n    image: a:1\n    extra_hosts: {entry}\n")
    with pytest.raises(ValueError, match="is not a plain hostname"):
        validate_compose_networks(path)


def test_dense_yaml_stops_parsing_at_the_node_limit(tmp_path):
    """Review (Codex, PR 659): 200,000 tiny nodes were all built before the size
    caps ran; the loader now stops at 50,000."""
    path = tmp_path / "docker-compose.yaml"
    path.write_text("services: {main: {image: a, labels: [" + "[]," * 200_000 + "]}}\n")
    with pytest.raises(ValueError, match="holds more than 50000 YAML nodes"):
        validate_compose_networks(path)


def test_a_task_may_not_define_harbors_egress_sidecar(tmp_path):
    """Review (Codex, PR 659): Compose merges same-named services, so a task service
    named as the sidecar would gain its NET_ADMIN and could replace its entrypoint."""
    from ge_core.harbor import compose_networks

    name = DockerEnvironment._EGRESS_CONTROL_SERVICE_NAME
    assert name == compose_networks._HARBOR_SIDECAR
    path = tmp_path / "docker-compose.yaml"
    path.write_text(f"services:\n  main: {{}}\n  {name}:\n    image: a:1\n")
    with pytest.raises(ValueError, match="is reserved for Harbor"):
        validate_compose_networks(path)


def test_merge_keys_are_charged_to_the_node_limit_before_they_copy(tmp_path):
    """Review (Codex, PR 659): `<<: [*a, *a, ...]` copied a 1,000-key anchor per
    alias inside PyYAML, after the node count and before the size caps. A nested
    inline anchor (`<<: [&b {<<: [*a, ...]}, *b, ...]`) then grew after it was
    charged, so each source is charged at its size once flattened."""
    path = tmp_path / "docker-compose.yaml"
    anchor = ", ".join(f"k{i}: 0" for i in range(1000))
    merges = ", ".join(["*a"] * 100)
    path.write_text(f"x-a: &a {{{anchor}}}\nservices:\n  main: {{<<: [{merges}]}}\n")
    with pytest.raises(ValueError, match="merges more than 50000 YAML pairs"):
        validate_compose_networks(path)

    small = ", ".join(f"k{i}: 0" for i in range(200))
    inner = ", ".join(["*a"] * 100)
    outer = ", ".join(["*b"] * 50)
    path.write_text(
        f"x-a: &a {{{small}}}\n"
        f"services:\n  main: {{<<: [&b {{<<: [{inner}]}}, {outer}]}}\n"
    )
    with pytest.raises(ValueError, match="merges more than 50000 YAML pairs"):
        validate_compose_networks(path)

    path.write_text(
        "x-common: &common\n  image: a:1\n  restart: 'no'\n"
        "services:\n  main:\n    <<: *common\n  db:\n    <<: [*common]\n"
    )
    assert validate_compose_networks(path)["services"]["db"]["image"] == "a:1"


def test_step_compose_membership_is_not_a_scan_of_every_step(tmp_path, monkeypatch):
    """Review (Greptile, PR 1712): a per-path `in` over the step tuple made a
    10,000-step check quadratic, 0.86 s locally and growing with each step."""
    from ge_core.harbor import task_compose

    scans = []

    class Paths(tuple):
        """Step Compose paths that record each linear membership scan."""

        def __contains__(self, item: object) -> bool:
            """Record the scan, then answer as a tuple does."""
            scans.append(item)
            return super().__contains__(item)

    (tmp_path / "task.toml").write_text(
        '[task]\nname = "a/b"\n[[steps]]\nname = "one"\n'
    )
    monkeypatch.setattr(
        task_compose,
        "step_compose_files",
        lambda raw: Paths(("steps/one/tests/docker-compose.yaml",)),
    )
    task_compose.validate_task_compose(tmp_path)
    assert scans == []
