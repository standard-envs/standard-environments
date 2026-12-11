"""Fast unit tests for `ge-docker` and `GeTeamEnvironment` (no Docker daemon)."""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ge_core.harbor.team_environment import (
    GE_DOCKER_BACKEND_NAME,
    GeTeamEnvironment,
    admit_team_agent_kwargs,
    is_team_job_config,
    team_environment_kwargs,
    team_sizing_inputs,
)


def _install_fake_bespokelabs(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[types.ModuleType, types.ModuleType]:
    """Install minimal `bespokelabs.sandbox` stubs (including `backends.docker`)."""
    pkg = types.ModuleType("bespokelabs")
    sandbox_pkg = types.ModuleType("bespokelabs.sandbox")
    backends_mod = types.ModuleType("bespokelabs.sandbox.backends")
    docker_backend_mod = types.ModuleType("bespokelabs.sandbox.backends.docker")
    exceptions_mod = types.ModuleType("bespokelabs.sandbox.exceptions")
    types_mod = types.ModuleType("bespokelabs.sandbox.types")

    class SandboxError(Exception):
        """Stub base sandbox error."""

        def __init__(self, message: str = "", **_kw: Any) -> None:
            """Initialize the stub error with a message."""
            super().__init__(message)

    class BackendNotInstalledError(SandboxError):
        """Stub missing-backend error."""

    class SandboxConfigurationError(SandboxError):
        """Stub configuration error."""

    class SandboxCreationError(SandboxError):
        """Stub creation error."""

    class SandboxExecutionError(SandboxError):
        """Stub execution error."""

    class SandboxNotFoundError(SandboxError):
        """Stub missing-sandbox error."""

    @dataclass(frozen=True)
    class NetworkPolicy:
        """Stub sandbox network policy."""

        mode: str = "public"
        domains: tuple[str, ...] = ()
        cidrs: tuple[str, ...] = ()

    @dataclass
    class SandboxConfig:
        """Stub sandbox creation config."""

        backend: str = "ge-docker"
        cpu: float = 1.0
        memory_mb: int = 1024
        timeout_secs: int = 600
        image: str | None = "ge-minimal:0.1.0"
        dockerfile: str | None = None
        context_dir: str | None = None
        env_vars: dict[str, str] = field(default_factory=dict)
        allow_internet: bool = True
        network: NetworkPolicy | None = None
        backend_options: dict[str, Any] = field(default_factory=dict)

    @dataclass
    class SandboxResult:
        """Stub command execution result."""

        stdout: str = ""
        stderr: str = ""
        exit_code: int = 0

    @dataclass
    class FileInfo:
        """Stub file listing entry."""

        path: str
        is_dir: bool = False
        size: int | None = None

    @dataclass
    class SnapshotInfo:
        """Stub snapshot metadata."""

        snapshot_id: str
        backend: str

    @dataclass
    class ExposedPort:
        """Stub exposed port descriptor."""

        port: int
        url: str
        headers: dict[str, str] = field(default_factory=dict)

    class DockerSession:
        """Stub upstream DockerSession base class."""

        def __init__(self, *, container: Any, timeout: int) -> None:
            """Store container and default timeout."""
            self._container = container
            self._timeout = timeout

        @property
        def sandbox_id(self) -> str:
            """Return the container ID."""
            return self._container.id

        @property
        def resume_token(self) -> dict[str, str]:
            """Return the container resume token."""
            return {"container_id": self._container.id}

        def destroy(self) -> None:
            """Remove the underlying container."""
            if self._container is not None:
                self._container.remove(force=True)

    class DockerClient:
        """Stub upstream DockerClient base class."""

        supports_dockerfile = True

        def __init__(self) -> None:
            """Initialize client state."""
            self._client: Any = None
            self._built_images: dict[tuple[str, str], str] = {}

        def _connect(self) -> Any:
            """Return the injected Docker client stub."""
            return self._client

        def _ensure_image(self, image: str) -> None:
            """Ensure *image* exists on the connected Docker client."""
            self._connect().images.get(image)

    backends_mod.BACKENDS = {}  # type: ignore[attr-defined]
    docker_backend_mod.DockerClient = DockerClient  # type: ignore[attr-defined]
    docker_backend_mod.DockerSession = DockerSession  # type: ignore[attr-defined]
    docker_backend_mod._DEFAULT_IMAGE = "python:3.11-slim"  # type: ignore[attr-defined]
    exceptions_mod.SandboxError = SandboxError  # type: ignore[attr-defined]
    exceptions_mod.BackendNotInstalledError = BackendNotInstalledError  # type: ignore[attr-defined]
    exceptions_mod.SandboxConfigurationError = SandboxConfigurationError  # type: ignore[attr-defined]
    exceptions_mod.SandboxCreationError = SandboxCreationError  # type: ignore[attr-defined]
    exceptions_mod.SandboxExecutionError = SandboxExecutionError  # type: ignore[attr-defined]
    exceptions_mod.SandboxNotFoundError = SandboxNotFoundError  # type: ignore[attr-defined]
    types_mod.NetworkPolicy = NetworkPolicy  # type: ignore[attr-defined]
    types_mod.SandboxConfig = SandboxConfig  # type: ignore[attr-defined]
    types_mod.SandboxResult = SandboxResult  # type: ignore[attr-defined]
    types_mod.FileInfo = FileInfo  # type: ignore[attr-defined]
    types_mod.SnapshotInfo = SnapshotInfo  # type: ignore[attr-defined]
    types_mod.ExposedPort = ExposedPort  # type: ignore[attr-defined]

    for name, module in (
        ("bespokelabs", pkg),
        ("bespokelabs.sandbox", sandbox_pkg),
        ("bespokelabs.sandbox.backends", backends_mod),
        ("bespokelabs.sandbox.backends.docker", docker_backend_mod),
        ("bespokelabs.sandbox.exceptions", exceptions_mod),
        ("bespokelabs.sandbox.types", types_mod),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delitem(sys.modules, "ge_core.harbor.ge_docker_backend", raising=False)
    backend_mod = importlib.import_module("ge_core.harbor.ge_docker_backend")
    return types_mod, backend_mod


class _FakeExecResult:
    """Fake docker-py exec result."""

    def __init__(
        self, exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b""
    ) -> None:
        """Store exit code and demuxed stdout/stderr."""
        self.exit_code = exit_code
        self.output = (stdout, stderr)


class _FakeContainer:
    """Fake docker-py container recording exec calls and network attachments."""

    def __init__(
        self,
        cid: str,
        name: str,
        kwargs: dict[str, Any],
        *,
        is_sidecar: bool = False,
    ) -> None:
        """Initialize container attributes."""
        self.id = cid
        self.name = name
        self.kwargs = kwargs
        self.status = "running"
        self.removed = False
        self.removed_volumes: bool | None = None
        self.exec_calls: list[list[str]] = []
        self._networks: dict[str, dict[str, str]] = {}
        self._is_sidecar = is_sidecar
        self.attrs: dict[str, Any] = {"NetworkSettings": {"Networks": self._networks}}

    def reload(self) -> None:
        """Refresh NetworkSettings snapshot."""
        self.attrs = {"NetworkSettings": {"Networks": dict(self._networks)}}

    def logs(self, **_kw: Any) -> list[bytes]:
        """Emit the Harbor sidecar ready marker."""
        return [
            b"harbor-docker-egress-control-sidecar ready: "
            b"initial egress policy is no-network\n"
        ]

    def exec_run(self, cmd: list[str], **_kw: Any) -> _FakeExecResult:
        """Record an exec command and return exit 0."""
        self.exec_calls.append(list(cmd))
        return _FakeExecResult(0, b"ok\n", b"")

    def remove(self, force: bool = False, v: bool = False) -> None:
        """Mark the container removed and record volume removal."""
        del force
        self.removed = True
        self.removed_volumes = v
        self.status = "exited"


class _FakeNetwork:
    """Fake docker-py network tracking IP allocation and membership."""

    def __init__(self, name: str, *, internal: bool, subnet_idx: int) -> None:
        """Initialize network metadata and IPAM config."""
        self.name = name
        self.internal = internal
        self.gateway = f"10.200.{subnet_idx}.1"
        self.removed = False
        self._next_host = 2
        self._subnet_idx = subnet_idx
        self.connected: list[str] = []
        self.attrs: dict[str, Any] = {
            "IPAM": {
                "Config": [
                    {"Gateway": self.gateway, "Subnet": f"10.200.{subnet_idx}.0/24"}
                ]
            }
        }

    def reload(self) -> None:
        """No-op network reload."""
        return

    def connect(self, container: _FakeContainer) -> None:
        """Attach *container* and assign a deterministic IP."""
        if "none" in container._networks and self.name != "none":
            raise RuntimeError("cannot connect network while attached to none")
        ip = f"10.200.{self._subnet_idx}.{self._next_host}"
        self._next_host += 1
        container._networks[self.name] = {"IPAddress": ip}
        self.connected.append(container.name)

    def disconnect(self, container: _FakeContainer, force: bool = False) -> None:
        """Detach *container* from this network."""
        del force
        container._networks.pop(self.name, None)
        if container.name in self.connected:
            self.connected.remove(container.name)

    def remove(self) -> None:
        """Mark the network removed."""
        self.removed = True


class _FakeDockerClient:
    """Fake docker-py client with in-memory containers and networks."""

    def __init__(self, *, fail_box_create: bool = False) -> None:
        """Initialize empty container and network registries."""
        self.fail_box_create = fail_box_create
        self._net_seq = 10
        self._ctr_seq = 0
        self.created_networks: dict[str, _FakeNetwork] = {
            "none": _FakeNetwork("none", internal=True, subnet_idx=0)
        }
        self.created_containers: dict[str, _FakeContainer] = {}
        self.images = self._Images()
        self.networks = self._Networks(self)
        self.containers = self._Containers(self)

    def ping(self) -> bool:
        """Simulate a reachable daemon."""
        return True

    class _Images:
        """Fake Docker images manager."""

        def get(self, ref: str) -> Any:
            """Return a fake image object for *ref*."""
            return types.SimpleNamespace(id=f"sha256:{ref}")

    class _Networks:
        """Fake Docker networks manager."""

        def __init__(self, parent: _FakeDockerClient) -> None:
            """Bind to the parent fake client."""
            self._p = parent

        def create(
            self, name: str, *, driver: str = "bridge", internal: bool = False
        ) -> _FakeNetwork:
            """Create and register a fake network."""
            del driver
            self._p._net_seq += 1
            net = _FakeNetwork(name, internal=internal, subnet_idx=self._p._net_seq)
            self._p.created_networks[name] = net
            return net

        def get(self, name: str) -> _FakeNetwork:
            """Return a registered fake network by name."""
            return self._p.created_networks[name]

    class _Containers:
        """Fake Docker containers manager."""

        def __init__(self, parent: _FakeDockerClient) -> None:
            """Bind to the parent fake client."""
            self._p = parent

        def run(self, **kwargs: Any) -> _FakeContainer:
            """Create and register a fake container."""
            self._p._ctr_seq += 1
            name = kwargs.get("name", f"ctr-{self._p._ctr_seq}")
            if self._p.fail_box_create and name.startswith("ge-team-box-"):
                raise RuntimeError("simulated workload start failure")
            cid = f"{self._p._ctr_seq:012x}" * 2
            ctr = _FakeContainer(
                cid, name, kwargs, is_sidecar=name.startswith("ge-team-netns-")
            )
            primary_net = kwargs.get("network")
            if primary_net and primary_net in self._p.created_networks:
                self._p.created_networks[primary_net].connect(ctr)
            self._p.created_containers[cid] = ctr
            return ctr

        def get(self, cid: str) -> _FakeContainer:
            """Return a registered fake container by ID or name, or raise NotFound."""
            if cid in self._p.created_containers:
                return self._p.created_containers[cid]
            for ctr in self._p.created_containers.values():
                if ctr.name == cid:
                    return ctr

            class NotFound(Exception):
                """Fake container-not-found error."""

            raise NotFound(cid)


def _make_client(
    monkeypatch: pytest.MonkeyPatch, *, fail_box_create: bool = False
) -> tuple[Any, _FakeDockerClient, types.ModuleType, types.ModuleType]:
    """Construct a `GeDockerClient` wired to `_FakeDockerClient`."""
    types_mod, backend_mod = _install_fake_bespokelabs(monkeypatch)
    fake_docker = _FakeDockerClient(fail_box_create=fail_box_create)
    client = backend_mod.GeDockerClient(sidecar_image="harbor-sidecar:test")
    client._client = fake_docker
    return client, fake_docker, types_mod, backend_mod


def test_register_ge_docker_backend_and_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registration exposes `ge-docker`, subclasses Docker backend, and sets modes."""
    _types_mod, backend_mod = _install_fake_bespokelabs(monkeypatch)
    backend_mod.register_ge_docker_backend()
    from bespokelabs.sandbox.backends import BACKENDS
    from bespokelabs.sandbox.backends.docker import DockerClient, DockerSession

    assert BACKENDS[GE_DOCKER_BACKEND_NAME] is backend_mod.GeDockerClient
    assert issubclass(backend_mod.GeDockerClient, DockerClient)
    assert issubclass(backend_mod.GeDockerSession, DockerSession)
    assert backend_mod.GeDockerClient.supports_dockerfile is True
    assert backend_mod.GeDockerClient.network_modes == frozenset(
        {"public", "none", "allowlist"}
    )
    assert hasattr(backend_mod.GeDockerSession, "set_network")


def test_hub_and_restricted_agent_topology_and_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hub and allowlist agent wire an internal link, hub-port nft, and teardown."""
    client, fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    port = hub.expose_port(8080)
    assert port.port == 8080
    assert port.url == f"http://{hub._hub_hostname}:8080"
    assert hub._owner.kwargs["extra_hosts"] == {hub._hub_hostname: "127.0.0.1"}
    assert hub._owner.kwargs["cap_drop"] == ["ALL"]
    assert hub._container.kwargs["cap_drop"] == ["NET_ADMIN", "NET_RAW"]
    assert hub._container.kwargs["network_mode"] == f"container:{hub._owner.id}"

    # Hub-only allowlist agent gets a dedicated --internal link and ZERO egress bridge
    agent = client.create(
        SandboxConfig(
            network=NetworkPolicy("allowlist", domains=(hub._hub_hostname,)),
            backend_options={
                "privileged": True,
                "cap_add": ["SYS_ADMIN"],
                "network_mode": "host",
                "volumes": ["/var/run/docker.sock:/var/run/docker.sock"],
                "devices": ["/dev/fuse:/dev/fuse"],
                "security_opt": ["seccomp=unconfined"],
                "labels": {"role": "agent"},
            },
        )
    )
    assert agent._egress_network is None
    assert agent._hub_link is not None
    assert agent._hub_link.network.internal is True
    assert (
        agent._owner.kwargs["extra_hosts"][hub._hub_hostname] == agent._hub_link.hub_ip
    )
    assert "privileged" not in agent._container.kwargs
    assert "cap_add" not in agent._container.kwargs
    assert agent._container.kwargs["volumes"] == ["/run/multi-agent-harness"]
    assert (
        "/var/run/docker.sock:/var/run/docker.sock"
        not in (agent._container.kwargs["volumes"])
    )
    assert "devices" not in agent._container.kwargs
    assert "security_opt" not in agent._container.kwargs
    assert agent._container.kwargs["network_mode"] == f"container:{agent._owner.id}"
    assert agent._container.kwargs["labels"] == {"role": "agent"}

    # Sidecar received bypass (hub /32 + !gateway), hub-port nft, and deny-all
    execs = agent._owner.exec_calls
    assert any(
        cmd[:2] == ["network-policy", "bypass"]
        and f"{agent._hub_link.hub_ip}/32" in cmd
        and f"!{agent._hub_link.gateway_ip}" in cmd
        for cmd in execs
    )
    assert any(cmd == ["network-policy", "deny-all"] for cmd in execs)
    assert any(
        cmd[0] == "python3"
        and len(cmd) > 3
        and "ge_team_hub_port" in cmd[3]
        and "tcp dport 8080" in cmd[3]
        for cmd in execs
    )

    # Dynamic policy switch on hub: public -> none -> allowlist
    hub.set_network(NetworkPolicy("none"))
    assert hub._egress_network.name not in hub._owner._networks
    assert any(cmd == ["network-policy", "deny-all"] for cmd in hub._owner.exec_calls)

    hub.set_network(NetworkPolicy("allowlist", domains=("api.openai.com",)))
    assert hub._egress_network.name in hub._owner._networks
    assert any(
        cmd == ["network-policy", "allow", "api.openai.com"]
        for cmd in hub._owner.exec_calls
    )

    # Destroy removes all containers and networks cleanly
    agent.destroy()
    hub.destroy()
    assert all(c.removed for c in fake_docker.created_containers.values())
    assert all(
        n.removed for name, n in fake_docker.created_networks.items() if name != "none"
    )


def test_agent_with_external_allowlist_creates_egress_and_filters_hub_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External allowlist agent gets an egress bridge while keeping hub internal."""
    client, _fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)
    agent = client.create(
        SandboxConfig(
            network=NetworkPolicy(
                "allowlist", domains=(hub._hub_hostname, "api.anthropic.com")
            )
        )
    )
    assert agent._egress_network is not None
    assert agent._egress_network.internal is False
    assert any(
        cmd == ["network-policy", "allow", "api.anthropic.com"]
        for cmd in agent._owner.exec_calls
    )
    agent.destroy()
    hub.destroy()


def test_partial_create_failure_cleans_up_owner_and_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workload startup failure cleans up owner container and created networks."""
    client, fake_docker, types_mod, _backend_mod = _make_client(
        monkeypatch, fail_box_create=True
    )
    SandboxConfig = types_mod.SandboxConfig
    from bespokelabs.sandbox.exceptions import SandboxCreationError

    with pytest.raises(SandboxCreationError, match="simulated workload start failure"):
        client.create(SandboxConfig())

    assert all(c.removed for c in fake_docker.created_containers.values())
    assert all(
        n.removed for name, n in fake_docker.created_networks.items() if name != "none"
    )


def test_resume_missing_container_raises_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resuming a nonexistent container raises `SandboxNotFoundError`."""
    client, _fake_docker, _types_mod, _backend_mod = _make_client(monkeypatch)
    from bespokelabs.sandbox.exceptions import SandboxNotFoundError

    with pytest.raises(SandboxNotFoundError):
        client.resume({"container_id": "missing-id"})


def test_offline_sandbox_on_none_disconnects_before_connecting_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching an offline sandbox from `none` to `public` detaches `none` first."""
    client, _fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    # Created offline with no live hub -> starts on Docker's exclusive `none` network.
    sb = client.create(SandboxConfig(network=NetworkPolicy("none")))
    assert "none" in sb._owner._networks
    sb.set_network(NetworkPolicy("public"))
    assert "none" not in sb._owner._networks
    assert sb._egress_network.name in sb._owner._networks
    sb.destroy()


def test_build_uses_buildkit_iidfile_and_caches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`_build` calls `docker buildx build --iidfile` and caches image IDs."""
    client, _fake_docker, _types_mod, backend_mod = _make_client(monkeypatch)
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        """Record the buildx invocation and write a fake image ID file."""
        calls.append(list(cmd))
        iid_path = Path(cmd[cmd.index("--iidfile") + 1])
        iid_path.write_text("sha256:" + "a" * 64 + "\n")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(backend_mod.subprocess, "run", _fake_run)
    first = client._build(str(dockerfile), str(tmp_path))
    second = client._build(str(dockerfile), str(tmp_path))
    assert first == "sha256:" + "a" * 64
    assert second == first
    assert len(calls) == 1
    assert calls[0][:3] == ["docker", "buildx", "build"]


def test_resume_restores_network_ownership_for_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`resume(session.session_state()).destroy()` removes egress and link networks."""
    client, fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)
    agent = client.create(
        SandboxConfig(
            network=NetworkPolicy(
                "allowlist", domains=(hub._hub_hostname, "api.openai.com")
            )
        )
    )
    agent_state = agent.session_state()
    hub_state = hub.session_state()

    resumed_agent = client.resume(agent_state)
    resumed_hub = client.resume(hub_state)
    resumed_agent.destroy()
    resumed_hub.destroy()

    assert all(c.removed for c in fake_docker.created_containers.values())
    assert all(
        n.removed for name, n in fake_docker.created_networks.items() if name != "none"
    )


def test_expose_port_seeds_prebaked_hub_runtime_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`expose_port` copies the pre-baked hub runtime archive into the hub container."""
    client, _fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    tar_file = tmp_path / "hub-runtime.tar"
    tar_file.write_bytes(b"fake-tar-payload")
    monkeypatch.setenv("GE_TEAM_HUB_RUNTIME_TAR", str(tar_file))

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    archived: list[tuple[str, bytes]] = []
    hub._container.put_archive = lambda dest, fh: archived.append((dest, fh.read()))
    hub.expose_port(8080)

    assert archived == [("/", b"fake-tar-payload")]
    hub.destroy()


def test_team_environment_helpers_and_delegation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GeTeamEnvironment` registers `ge-docker`, strips docker kwargs, validates."""
    _types_mod, backend_mod = _install_fake_bespokelabs(monkeypatch)
    captured: dict[str, Any] = {}

    class _FakeTeamEnv:
        """Fake upstream TeamEnvironment capturing constructor args."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """Capture positional and keyword arguments."""
            captured["args"] = args
            captured["kwargs"] = kwargs

    fake_mah = types.ModuleType("multi_agent_harness")
    fake_harbor = types.ModuleType("multi_agent_harness.harbor")
    fake_env = types.ModuleType("multi_agent_harness.harbor.environment")
    fake_env.TeamEnvironment = _FakeTeamEnv  # type: ignore[attr-defined]
    for name, module in (
        ("multi_agent_harness", fake_mah),
        ("multi_agent_harness.harbor", fake_harbor),
        ("multi_agent_harness.harbor.environment", fake_env),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    env = GeTeamEnvironment(
        enable_ssh=False,
        requested_docker_stream=True,
        auto_mounting=True,
        n_agents=4,
        backend="docker",
    )
    assert isinstance(env, _FakeTeamEnv)
    assert captured["kwargs"] == {
        "n_agents": 4,
        "backend": "ge-docker",
        "hub_size_at": "start",
    }
    from bespokelabs.sandbox.backends import BACKENDS

    assert BACKENDS["ge-docker"] is backend_mod.GeDockerClient
    assert is_team_job_config({"agents": [{"name": "team-agent"}]}) is True
    assert is_team_job_config({"agents": [{"name": "codex"}]}) is False
    assert (
        is_team_job_config({"agents": [{"name": "team-agent"}, {"name": "codex"}]})
        is False
    )
    assert team_sizing_inputs(
        {"environment": {"kwargs": {"n_agents": "4", "hub_cpus": 2}}}
    ) == (4, 2, None)
    assert team_environment_kwargs(
        {
            "enable_ssh": False,
            "backend_options": {"volumes": ["/:/host"]},
            "n_agents": 3,
        }
    ) == {
        "n_agents": 3,
        "backend": "ge-docker",
        "hub_size_at": "start",
    }
    assert admit_team_agent_kwargs(
        {
            "harness": "codex",
            "orchestration": "lead",
            "agent_names": "alice,bob",
            "max_turns": 20,
        }
    ) == {
        "harness": "codex",
        "orchestration": "lead",
        "agent_names": "alice,bob",
        "max_turns": 20,
    }
    with pytest.raises(ValueError, match="not admitted"):
        admit_team_agent_kwargs({"unknown_flag": "x"})
    for bad_orch in ("../evil.py", "local.py", "/abs/path.py"):
        with pytest.raises(ValueError, match="bundled strategy"):
            admit_team_agent_kwargs({"orchestration": bad_orch})
    for bad_harness in ("antigravity", "", 123, True):
        with pytest.raises(ValueError, match="harness"):
            admit_team_agent_kwargs({"harness": bad_harness})
    for bad_names in (1, "", "  ", "alice,", ",bob", True):
        with pytest.raises(ValueError, match="agent_names"):
            admit_team_agent_kwargs({"agent_names": bad_names})
    for bad_turns in (-1, 0, True, "5", 1.5):
        with pytest.raises(ValueError, match="max_turns"):
            admit_team_agent_kwargs({"max_turns": bad_turns})


def test_failed_hub_attach_detaches_and_removes_link_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hub policy failure on link attach detaches hub and removes link."""
    client, fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig
    from bespokelabs.sandbox.exceptions import SandboxCreationError

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)

    orig_exec = hub._owner.exec_run

    def _fail_bypass(cmd: list[str], **kw: Any) -> Any:
        """Fail when updating hub bypass rules on agent link attach."""
        if cmd[:2] == ["network-policy", "bypass"]:
            return _FakeExecResult(1, b"", b"simulated bypass failure")
        return orig_exec(cmd, **kw)

    hub._owner.exec_run = _fail_bypass

    orig_create = fake_docker.networks.create

    def _strict_create(
        name: str, *, driver: str = "bridge", internal: bool = False
    ) -> _FakeNetwork:
        """Return a fake network that refuses remove() while endpoints remain."""
        net = orig_create(name, driver=driver, internal=internal)
        orig_remove = net.remove

        def _strict_remove() -> None:
            """Raise if any container is still connected."""
            if net.connected:
                raise RuntimeError(f"network {net.name} has active endpoints")
            orig_remove()

        net.remove = _strict_remove  # type: ignore[method-assign]
        return net

    fake_docker.networks.create = _strict_create  # type: ignore[method-assign]

    with pytest.raises(SandboxCreationError, match="simulated bypass failure"):
        client.create(
            SandboxConfig(
                network=NetworkPolicy("allowlist", domains=(hub._hub_hostname,))
            )
        )

    assert hub._attached_links == {}
    link_nets = [
        n
        for name, n in fake_docker.created_networks.items()
        if name.startswith("ge-team-link-")
    ]
    assert len(link_nets) == 1
    assert link_nets[0].connected == []
    assert link_nets[0].removed is True
    hub.destroy()


def test_resume_reregisters_exposed_hub_for_subsequent_agents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`resume()` restores `exposed_port` and re-registers the hub for new agents."""
    client, fake_docker, types_mod, backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)
    hub_state = hub.session_state()

    client2 = backend_mod.GeDockerClient(sidecar_image="harbor-egress-sidecar:test")
    monkeypatch.setattr(client2, "_connect", lambda: fake_docker)
    resumed_hub = client2.resume(hub_state)
    agent = client2.create(
        SandboxConfig(
            network=NetworkPolicy("allowlist", domains=(resumed_hub._hub_hostname,))
        )
    )
    assert resumed_hub._exposed_port == 8080
    assert agent._hub_link is not None
    assert agent._hub_link.hub is resumed_hub
    assert agent._hub_link.hub_port == 8080
    agent.destroy()
    resumed_hub.destroy()


def test_destroy_cleans_up_sidecar_and_networks_even_if_container_remove_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`destroy()` removes sidecar and networks even if container removal fails."""
    client, _fake_docker, types_mod, _backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)
    agent = client.create(
        SandboxConfig(
            network=NetworkPolicy(
                "allowlist", domains=(hub._hub_hostname, "example.com")
            )
        )
    )
    owner = agent._owner
    egress_net = agent._egress_network
    link_net = agent._hub_link.network

    def _boom(*_a: Any, **_kw: Any) -> None:
        """Simulate transient Docker API failure on workload container removal."""
        raise RuntimeError("transient docker remove error")

    agent._container.remove = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="transient docker remove error"):
        agent.destroy()

    assert owner.removed is True
    assert egress_net.removed is True
    assert link_net.removed is True
    assert hub._attached_links == {}
    hub.destroy()


def test_wait_sidecar_ready_times_out_closes_stream_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A silent sidecar log stream times out, closes the stream, and cleans up."""
    import threading

    client, fake_docker, types_mod, backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig
    from bespokelabs.sandbox.exceptions import SandboxCreationError

    assert backend_mod._SIDECAR_READY_TIMEOUT_SEC == 60.0
    monkeypatch.setattr(backend_mod, "_SIDECAR_READY_TIMEOUT_SEC", 0.05)

    class _StalledStream:
        """Fake CancellableStream that blocks until closed without emitting ready."""

        def __init__(self) -> None:
            """Initialize close event and state."""
            self.closed = False
            self._unblock = threading.Event()

        def __iter__(self) -> _StalledStream:
            """Return iterator."""
            return self

        def __next__(self) -> bytes:
            """Block until closed, then end iteration."""
            self._unblock.wait(timeout=5.0)
            raise StopIteration

        def close(self) -> None:
            """Mark stream closed and unblock the reader thread."""
            self.closed = True
            self._unblock.set()

    stream = _StalledStream()
    orig_run = fake_docker.containers.run

    def _run_stalled(*args: Any, **kwargs: Any) -> _FakeContainer:
        """Return a sidecar whose followed log stream never emits ready."""
        container = orig_run(*args, **kwargs)
        if str(kwargs.get("name", "")).startswith("ge-team-netns-"):
            container.logs = lambda **_kw: stream  # type: ignore[method-assign]
        return container

    fake_docker.containers.run = _run_stalled  # type: ignore[method-assign]

    with pytest.raises(SandboxCreationError, match="did not become ready"):
        client.create(SandboxConfig(network=NetworkPolicy("public")))

    assert stream._unblock.wait(timeout=1.0) is True
    assert stream.closed is True
    sidecars = [
        c
        for c in fake_docker.created_containers.values()
        if c.name.startswith("ge-team-netns-")
    ]
    assert len(sidecars) == 1
    assert sidecars[0].removed is True
    egress_nets = [
        n
        for name, n in fake_docker.created_networks.items()
        if name.startswith("ge-team-egress-")
    ]
    assert len(egress_nets) == 1
    assert egress_nets[0].removed is True


def test_wait_sidecar_ready_bounds_stalled_logs_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`owner.logs()` itself is bounded by the sidecar readiness deadline."""
    import threading
    import time

    _client, _fake_docker, _types_mod, backend_mod = _make_client(monkeypatch)
    release = threading.Event()
    late_closed = threading.Event()

    class _LateStream:
        """Stream returned after the deadline expires."""

        def __iter__(self) -> _LateStream:
            """Return iterator."""
            return self

        def __next__(self) -> bytes:
            """Yield nothing."""
            raise StopIteration

        def close(self) -> None:
            """Record that the late stream was closed immediately."""
            late_closed.set()

    class _SlowOwner:
        """Fake container whose logs() API call blocks past the readiness timeout."""

        status = "running"

        def logs(self, **_kw: Any) -> _LateStream:
            """Block until released, then return a stream."""
            release.wait(timeout=2.0)
            return _LateStream()

        def reload(self) -> None:
            """No-op reload."""

    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="did not become ready"):
        backend_mod._wait_sidecar_ready(_SlowOwner(), timeout=0.05)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    release.set()
    assert late_closed.wait(timeout=1.0) is True


def test_wait_sidecar_ready_eof_does_not_call_blocking_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Log-stream EOF fails immediately without starting a blocking `reload()` call."""
    _client, _fake_docker, _types_mod, backend_mod = _make_client(monkeypatch)
    reload_called = False

    class _EofOwner:
        """Container whose log stream hits EOF without emitting the ready marker."""

        status = "exited"

        def logs(self, **_kw: Any) -> Any:
            """Yield an error line then EOF without the ready marker."""
            return iter([b"sidecar crashed early\n"])

        def reload(self) -> None:
            """Record if a blocking Docker inspect was started after EOF."""
            nonlocal reload_called
            reload_called = True

    with pytest.raises(
        RuntimeError, match="egress sidecar exited before ready.*sidecar crashed early"
    ):
        backend_mod._wait_sidecar_ready(_EofOwner(), timeout=0.5)
    assert reload_called is False


def test_hub_secret_dir_gets_anonymous_volume_removed_on_destroy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every `ge-docker` box mounts `/run/multi-agent-harness` removed with `v=True`."""
    client, _fake_docker, types_mod, backend_mod = _make_client(monkeypatch)
    NetworkPolicy = types_mod.NetworkPolicy
    SandboxConfig = types_mod.SandboxConfig

    hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    hub.expose_port(8080)
    # Second hub created while first hub is still registered also gets the volume.
    second_hub = client.create(SandboxConfig(network=NetworkPolicy("public")))
    agent = client.create(
        SandboxConfig(
            network=NetworkPolicy("allowlist", domains=(hub._hub_hostname,)),
            backend_options={"volumes": ["/:/host"]},
        )
    )

    assert hub._container.kwargs["volumes"] == ["/run/multi-agent-harness"]
    assert second_hub._container.kwargs["volumes"] == ["/run/multi-agent-harness"]
    assert agent._container.kwargs["volumes"] == ["/run/multi-agent-harness"]

    hub_ctr = hub._container
    second_hub_ctr = second_hub._container
    agent_ctr = agent._container
    agent.destroy()
    second_hub.destroy()

    # Transient remove failure keeps `_container` so a retry deletes container + volume.
    orig_remove = hub_ctr.remove
    calls = 0

    def _flaky_remove(force: bool = False, v: bool = False) -> None:
        """Fail first removal with a transient error, succeed on retry."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient daemon 500")
        orig_remove(force=force, v=v)

    hub_ctr.remove = _flaky_remove
    with pytest.raises(RuntimeError, match="transient daemon 500"):
        hub.destroy()
    assert hub._container is hub_ctr
    assert hub_ctr.removed is False

    hub.destroy()
    assert hub._container is None
    assert hub_ctr.removed is True
    assert hub_ctr.removed_volumes is True
    assert second_hub_ctr.removed is True
    assert second_hub_ctr.removed_volumes is True
    assert agent_ctr.removed_volumes is True

    # Already-gone (`NotFound`) clears `_container` cleanly on destroy.
    gone_hub = client.create(SandboxConfig(network=NetworkPolicy("public")))

    class NotFound(Exception):
        """Fake docker NotFound error."""

    def _not_found_remove(**_kw: Any) -> None:
        """Simulate an already-removed container."""
        raise NotFound("gone")

    gone_hub._container.remove = _not_found_remove
    gone_hub.destroy()
    assert gone_hub._container is None

    # Partial cleanup after workload creation failure also removes volumes with v=True.
    partial_ctr = _FakeContainer("p1", "ge-team-box-p1", {})
    backend_mod._cleanup_partial(
        container=partial_ctr, owner=None, egress_net=None, hub_link=None
    )
    assert partial_ctr.removed is True
    assert partial_ctr.removed_volumes is True

    # Box created before `containers.run` raises during start is removed by name.
    orig_run = _fake_docker.containers.run

    def _fail_after_create(**kw: Any) -> _FakeContainer:
        """Create and register the box, then simulate a container.start() failure."""
        ctr = orig_run(**kw)
        if str(kw.get("name", "")).startswith("ge-team-box-"):
            raise RuntimeError("simulated container start failure")
        return ctr

    _fake_docker.containers.run = _fail_after_create
    from bespokelabs.sandbox.exceptions import SandboxCreationError

    with pytest.raises(SandboxCreationError, match="simulated container start failure"):
        client.create(SandboxConfig(network=NetworkPolicy("public")))
    unstarted = [
        c
        for c in _fake_docker.created_containers.values()
        if c.name.startswith("ge-team-box-")
        and c not in (hub_ctr, second_hub_ctr, agent_ctr)
    ]
    assert len(unstarted) >= 1
    assert unstarted[-1].removed is True
    assert unstarted[-1].removed_volumes is True
