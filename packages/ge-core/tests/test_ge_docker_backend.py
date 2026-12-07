"""Fast unit tests for `ge-docker` and `GeTeamEnvironment` (no Docker daemon)."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ge_core.harbor import ge_docker_backend as mod
from ge_core.harbor.team_environment import (
    GeTeamEnvironment,
    admit_team_agent_kwargs,
    is_team_job_config,
    team_environment_kwargs,
    team_sizing_inputs,
)


def _install_fake_bespokelabs(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Install minimal `bespokelabs.sandbox` stubs in `sys.modules`."""
    pkg = types.ModuleType("bespokelabs")
    sandbox_pkg = types.ModuleType("bespokelabs.sandbox")
    backends_mod = types.ModuleType("bespokelabs.sandbox.backends")
    exceptions_mod = types.ModuleType("bespokelabs.sandbox.exceptions")
    types_mod = types.ModuleType("bespokelabs.sandbox.types")

    class SandboxError(Exception):
        def __init__(self, message: str = "", **_kw: Any) -> None:
            super().__init__(message)

    class BackendNotInstalledError(SandboxError):
        pass

    class SandboxConfigurationError(SandboxError):
        pass

    class SandboxCreationError(SandboxError):
        pass

    class SandboxExecutionError(SandboxError):
        pass

    class SandboxNotFoundError(SandboxError):
        pass

    @dataclass(frozen=True)
    class NetworkPolicy:
        mode: str = "public"
        domains: tuple[str, ...] = ()
        cidrs: tuple[str, ...] = ()

    @dataclass
    class SandboxConfig:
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
        stdout: str = ""
        stderr: str = ""
        exit_code: int = 0

    @dataclass
    class FileInfo:
        path: str
        is_dir: bool = False
        size: int | None = None

    @dataclass
    class SnapshotInfo:
        snapshot_id: str
        backend: str

    @dataclass
    class ExposedPort:
        port: int
        url: str
        headers: dict[str, str] = field(default_factory=dict)

    backends_mod.BACKENDS = {}  # type: ignore[attr-defined]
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
        ("bespokelabs.sandbox.exceptions", exceptions_mod),
        ("bespokelabs.sandbox.types", types_mod),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    return types_mod


class _FakeExecResult:
    def __init__(
        self, exit_code: int = 0, stdout: bytes = b"", stderr: bytes = b""
    ) -> None:
        self.exit_code = exit_code
        self.output = (stdout, stderr)


class _FakeContainer:
    def __init__(
        self,
        cid: str,
        name: str,
        kwargs: dict[str, Any],
        *,
        is_sidecar: bool = False,
    ) -> None:
        self.id = cid
        self.name = name
        self.kwargs = kwargs
        self.status = "running"
        self.removed = False
        self.exec_calls: list[list[str]] = []
        self._networks: dict[str, dict[str, str]] = {}
        self._is_sidecar = is_sidecar
        self.attrs: dict[str, Any] = {"NetworkSettings": {"Networks": self._networks}}

    def reload(self) -> None:
        self.attrs = {"NetworkSettings": {"Networks": dict(self._networks)}}

    def logs(self, **_kw: Any) -> list[bytes]:
        return [
            b"harbor-docker-egress-control-sidecar ready: "
            b"initial egress policy is no-network\n"
        ]

    def exec_run(self, cmd: list[str], **_kw: Any) -> _FakeExecResult:
        self.exec_calls.append(list(cmd))
        return _FakeExecResult(0, b"ok\n", b"")

    def remove(self, force: bool = False) -> None:
        del force
        self.removed = True
        self.status = "exited"


class _FakeNetwork:
    def __init__(self, name: str, *, internal: bool, subnet_idx: int) -> None:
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
        return

    def connect(self, container: _FakeContainer) -> None:
        if "none" in container._networks and self.name != "none":
            raise RuntimeError("cannot connect network while attached to none")
        ip = f"10.200.{self._subnet_idx}.{self._next_host}"
        self._next_host += 1
        container._networks[self.name] = {"IPAddress": ip}
        self.connected.append(container.name)

    def disconnect(self, container: _FakeContainer, force: bool = False) -> None:
        del force
        container._networks.pop(self.name, None)
        if container.name in self.connected:
            self.connected.remove(container.name)

    def remove(self) -> None:
        self.removed = True


class _FakeDockerClient:
    def __init__(self, *, fail_box_create: bool = False) -> None:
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
        return True

    class _Images:
        def get(self, ref: str) -> Any:
            return types.SimpleNamespace(id=f"sha256:{ref}")

    class _Networks:
        def __init__(self, parent: _FakeDockerClient) -> None:
            self._p = parent

        def create(
            self, name: str, *, driver: str = "bridge", internal: bool = False
        ) -> _FakeNetwork:
            del driver
            self._p._net_seq += 1
            net = _FakeNetwork(name, internal=internal, subnet_idx=self._p._net_seq)
            self._p.created_networks[name] = net
            return net

        def get(self, name: str) -> _FakeNetwork:
            return self._p.created_networks[name]

    class _Containers:
        def __init__(self, parent: _FakeDockerClient) -> None:
            self._p = parent

        def run(self, **kwargs: Any) -> _FakeContainer:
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
            if cid not in self._p.created_containers:

                class NotFound(Exception):
                    pass

                raise NotFound(cid)
            return self._p.created_containers[cid]


def _make_client(
    monkeypatch: pytest.MonkeyPatch, *, fail_box_create: bool = False
) -> tuple[mod.GeDockerClient, _FakeDockerClient, types.ModuleType]:
    types_mod = _install_fake_bespokelabs(monkeypatch)
    fake_docker = _FakeDockerClient(fail_box_create=fail_box_create)
    client = mod.GeDockerClient(sidecar_image="harbor-sidecar:test")
    client._client = fake_docker
    return client, fake_docker, types_mod


def test_register_ge_docker_backend_and_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_bespokelabs(monkeypatch)
    mod.register_ge_docker_backend()
    from bespokelabs.sandbox.backends import BACKENDS

    assert BACKENDS["ge-docker"] is mod.GeDockerClient
    assert mod.GeDockerClient.supports_dockerfile is True
    assert mod.GeDockerClient.network_modes == frozenset(
        {"public", "none", "allowlist"}
    )
    assert hasattr(mod.GeDockerSession, "set_network")


def test_hub_and_restricted_agent_topology_and_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, fake_docker, types_mod = _make_client(monkeypatch)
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
    assert "volumes" not in agent._container.kwargs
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
    client, _fake_docker, types_mod = _make_client(monkeypatch)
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
    client, fake_docker, types_mod = _make_client(monkeypatch, fail_box_create=True)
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
    client, _fake_docker, _types_mod = _make_client(monkeypatch)
    from bespokelabs.sandbox.exceptions import SandboxNotFoundError

    with pytest.raises(SandboxNotFoundError):
        client.resume({"container_id": "missing-id"})


def test_offline_sandbox_on_none_disconnects_before_connecting_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _fake_docker, types_mod = _make_client(monkeypatch)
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
    client, _fake_docker, _types_mod = _make_client(monkeypatch)
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kw: Any) -> Any:
        calls.append(list(cmd))
        iid_path = Path(cmd[cmd.index("--iidfile") + 1])
        iid_path.write_text("sha256:" + "a" * 64 + "\n")
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(mod.subprocess, "run", _fake_run)
    first = client._build(str(dockerfile), str(tmp_path))
    second = client._build(str(dockerfile), str(tmp_path))
    assert first == "sha256:" + "a" * 64
    assert second == first
    assert len(calls) == 1
    assert calls[0][:3] == ["docker", "buildx", "build"]


def test_expose_port_seeds_prebaked_hub_runtime_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, _fake_docker, types_mod = _make_client(monkeypatch)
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
    _install_fake_bespokelabs(monkeypatch)
    captured: dict[str, Any] = {}

    class _FakeTeamEnv:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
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

    assert BACKENDS["ge-docker"] is mod.GeDockerClient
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
    assert admit_team_agent_kwargs({"harness": "codex", "orchestration": "lead"}) == {
        "harness": "codex",
        "orchestration": "lead",
    }
    with pytest.raises(ValueError, match="not admitted"):
        admit_team_agent_kwargs({"unknown_flag": "x"})
    for bad_orch in ("../evil.py", "local.py", "/abs/path.py"):
        with pytest.raises(ValueError, match="bundled strategy"):
            admit_team_agent_kwargs({"orchestration": bad_orch})
