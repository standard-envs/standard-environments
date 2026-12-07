"""Isolated Docker sandbox backend (`ge-docker`) for multi-agent-harness teams.

Registers a `bespokelabs-sandbox` backend that isolates the hub and each agent
inside its own network namespace owned by GE's pre-staged egress-control sidecar
(`harbor-egress-sidecar`), with dedicated per-agent `--internal` hub links.

Every packet filter rule (`nft` + transparent `egress-proxy` + `dns-snoop`)
runs strictly inside each container's network namespace: the host firewall is
never modified, runner traffic cannot be disrupted, and kernel teardown removes
all rules automatically when containers are deleted.
"""

from __future__ import annotations

import contextlib
import io
import ipaddress
import os
import pathlib
import subprocess
import tarfile
import tempfile
import threading
import uuid
from dataclasses import dataclass
from typing import Any

from ge_core.gcp_batch.egress import sidecar_local_name

BACKEND_NAME = "ge-docker"
_DEFAULT_IMAGE = "python:3.12-slim"
_HUB_HOST_SUFFIX = ".ge.internal"
_SIDECAR_READY_MARKER = "harbor-docker-egress-control-sidecar ready:"
_HUB_PORT_TABLE = "ge_team_hub_port"
_DEFAULT_HUB_RUNTIME_TAR = "/opt/ge/hub-runtime.tar"
_PRIVATE_DENY_CIDRS: tuple[str, ...] = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.88.99.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/3",
)
_ALLOWED_BACKEND_OPTIONS = frozenset(
    {"labels", "working_dir", "user", "stop_signal", "shm_size"}
)


def _sdk_exceptions() -> tuple[Any, ...]:
    from bespokelabs.sandbox.exceptions import (
        BackendNotInstalledError,
        SandboxConfigurationError,
        SandboxCreationError,
        SandboxExecutionError,
        SandboxNotFoundError,
    )

    return (
        BackendNotInstalledError,
        SandboxConfigurationError,
        SandboxCreationError,
        SandboxExecutionError,
        SandboxNotFoundError,
    )


def _network_gateway(network: Any) -> str | None:
    """Return the IPv4 gateway address of a Docker network, or None."""
    network.reload()
    configs = (network.attrs.get("IPAM") or {}).get("Config") or []
    for cfg in configs:
        raw = str((cfg or {}).get("Gateway") or "").split("/")[0].strip()
        if not raw:
            continue
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.version == 4 and not addr.is_unspecified:
            return str(addr)
    return None


def _container_ip_on_network(container: Any, network_name: str) -> str:
    """Return *container*'s IPv4 address on *network_name*."""
    container.reload()
    networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
    entry = networks.get(network_name) or {}
    ip_str = str(entry.get("IPAddress") or "").strip()
    if not ip_str:
        raise RuntimeError(
            f"container {container.id[:12]} has no IPv4 address on {network_name}"
        )
    addr = ipaddress.ip_address(ip_str)
    if addr.version != 4:
        raise RuntimeError(f"expected IPv4 address on {network_name}, got {ip_str!r}")
    return str(addr)


def _wait_sidecar_ready(owner: Any) -> None:
    """Block on the sidecar log stream until its FIFO-driven ready line arrives."""
    buf = ""
    for chunk in owner.logs(stream=True, follow=True):
        text = (
            chunk.decode("utf-8", errors="replace")
            if isinstance(chunk, bytes)
            else str(chunk)
        )
        buf += text
        if _SIDECAR_READY_MARKER in buf:
            return
    owner.reload()
    raise RuntimeError(
        f"egress sidecar exited before ready (status={owner.status}): {buf[-400:]}"
    )


def _run_sidecar_cmd(
    owner: Any, cmd: list[str], *, stdin_bytes: bytes | None = None
) -> str:
    """Run a control command inside the netns-owner sidecar and fail closed on error."""
    if stdin_bytes is not None:
        # Pass small nft rulesets via argv -> stdin to avoid shell quoting.
        runner = (
            "import subprocess, sys; "
            "p = subprocess.run("
            "sys.argv[2:], input=sys.argv[1].encode(), capture_output=True); "
            "sys.stdout.buffer.write(p.stdout); "
            "sys.stderr.buffer.write(p.stderr); "
            "raise SystemExit(p.returncode)"
        )
        res = owner.exec_run(
            ["python3", "-c", runner, stdin_bytes.decode("utf-8"), *cmd],
            demux=True,
        )
    else:
        res = owner.exec_run(cmd, demux=True)
    stdout_b, stderr_b = res.output
    stdout = (stdout_b or b"").decode("utf-8", errors="replace")
    stderr = (stderr_b or b"").decode("utf-8", errors="replace")
    if res.exit_code != 0:
        detail = (stderr or stdout).strip()[:400]
        raise RuntimeError(
            f"sidecar command {cmd[0]!r} failed (exit {res.exit_code}): {detail}"
        )
    return stdout


def _hub_port_nft_ruleset(hub_ip: str, port: int) -> str:
    ipaddress.IPv4Address(hub_ip)
    if not 1 <= port <= 65535:
        raise ValueError(f"invalid hub port {port}")
    return (
        f"add table inet {_HUB_PORT_TABLE}\n"
        f"delete table inet {_HUB_PORT_TABLE}\n"
        f"table inet {_HUB_PORT_TABLE} {{\n"
        f"  chain output {{\n"
        f"    type filter hook output priority -160; policy accept;\n"
        f"    ip daddr {hub_ip} tcp dport {port} accept\n"
        f"    ip daddr {hub_ip} reject\n"
        f"  }}\n"
        f"}}\n"
    )


@dataclass(frozen=True)
class _HubLink:
    hub: GeDockerSession
    hub_hostname: str
    hub_port: int
    network: Any
    hub_ip: str
    gateway_ip: str | None


class _ProviderStateProxy:
    """Lightweight handle surfaced to sandbox_status() via provider_handle()."""

    def __init__(self, container: Any) -> None:
        self._container = container

    @property
    def state(self) -> str:
        try:
            self._container.reload()
            status = str(self._container.status or "").lower()
        except Exception:  # noqa: BLE001
            return "not_found"
        if status in ("exited", "dead"):
            return "stopped"
        return status


class GeDockerClient:
    """Factory for isolated Docker team sandboxes (`ge-docker`)."""

    supports_dockerfile = True
    network_modes = frozenset({"public", "none", "allowlist"})
    network_option_keys = frozenset(
        {"network_mode", "network", "network_disabled", "networking_config"}
    )

    def __init__(self, *, sidecar_image: str | None = None) -> None:
        BackendNotInstalledError, *_ = _sdk_exceptions()
        try:
            import docker
        except ImportError as exc:
            raise BackendNotInstalledError(
                "Docker SDK not installed. Run: pip install docker"
            ) from exc
        self._docker = docker
        self._client: Any = None
        self._connect_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._built_images: dict[tuple[str, str], str] = {}
        self._exposed_hubs: dict[str, tuple[GeDockerSession, int]] = {}
        self._sidecar_image_override = sidecar_image

    def _connect(self) -> Any:
        _, _, SandboxCreationError, _, _ = _sdk_exceptions()
        if self._client is None:
            with self._connect_lock:
                if self._client is None:
                    try:
                        client = self._docker.from_env()
                        client.ping()
                    except Exception as exc:
                        raise SandboxCreationError(
                            f"Cannot connect to Docker daemon: {exc}",
                            backend=BACKEND_NAME,
                            op="connect",
                        ) from exc
                    self._client = client
        return self._client

    def _resolve_sidecar_image(self) -> str:
        _, _, SandboxCreationError, _, _ = _sdk_exceptions()
        ref = (
            self._sidecar_image_override
            or os.environ.get("GE_DOCKER_SIDECAR_IMAGE")
            or sidecar_local_name()
        )
        try:
            img = self._connect().images.get(ref)
        except Exception as exc:
            raise SandboxCreationError(
                f"ge-docker requires pre-staged egress sidecar image {ref!r}: {exc}",
                backend=BACKEND_NAME,
                op="create",
            ) from exc
        return str(img.id)

    def _register_exposed_hub(
        self, hub: GeDockerSession, hostname: str, port: int
    ) -> None:
        with self._state_lock:
            self._exposed_hubs[hostname] = (hub, port)

    def _unregister_hub(self, hostname: str) -> None:
        with self._state_lock:
            self._exposed_hubs.pop(hostname, None)

    def _find_hub_for_policy(
        self, policy: Any
    ) -> tuple[GeDockerSession, str, int] | None:
        with self._state_lock:
            if not self._exposed_hubs:
                return None
            if policy is not None and policy.mode == "allowlist":
                for domain in policy.domains:
                    match = self._exposed_hubs.get(domain)
                    if match is not None:
                        hub, port = match
                        if hub._alive:
                            return hub, domain, port
            # Public/unlisted agents attach to the most recently exposed live hub.
            for hostname, (hub, port) in reversed(list(self._exposed_hubs.items())):
                if hub._alive:
                    return hub, hostname, port
            return None

    def resume(self, data: dict) -> GeDockerSession:
        _, _, SandboxCreationError, _, SandboxNotFoundError = _sdk_exceptions()
        client = self._connect()
        container_id = data.get("container_id")
        try:
            container = client.containers.get(container_id)
        except Exception as exc:
            if exc.__class__.__name__ == "NotFound":
                raise SandboxNotFoundError(
                    f"Docker sandbox '{container_id}' not found",
                    backend=BACKEND_NAME,
                    op="resume",
                ) from exc
            raise SandboxCreationError(
                f"Cannot resume ge-docker sandbox '{container_id}': {exc}",
                backend=BACKEND_NAME,
                op="resume",
            ) from exc
        owner = None
        owner_id = data.get("owner_id")
        if owner_id:
            try:
                owner = client.containers.get(owner_id)
            except Exception:  # noqa: BLE001
                owner = None
        return GeDockerSession(
            client=self,
            docker_client=client,
            container=container,
            owner=owner,
            short_id=str(data.get("short_id") or container.id[:12]),
            hub_hostname=str(data.get("hub_hostname") or ""),
            egress_network=None,
            egress_gateway=None,
            hub_link=None,
            timeout=int(data.get("timeout", 600)),
        )

    def create(self, config: Any) -> GeDockerSession:
        from bespokelabs.sandbox.types import NetworkPolicy

        _, _, SandboxCreationError, _, _ = _sdk_exceptions()
        docker_client = self._connect()
        sidecar_image = self._resolve_sidecar_image()

        if config.dockerfile:
            image = self._build(config.dockerfile, config.context_dir)
        else:
            image = config.image or _DEFAULT_IMAGE
            self._ensure_image(image)

        policy = config.network
        if policy is None:
            policy = NetworkPolicy("public" if config.allow_internet else "none")

        short_id = uuid.uuid4().hex[:12]
        hub_hostname = f"ge-hub-{short_id}{_HUB_HOST_SUFFIX}"

        hub_target = self._find_hub_for_policy(policy)
        hub_link: _HubLink | None = None
        egress_net = None
        egress_gateway: str | None = None
        owner = None
        container = None

        try:
            if hub_target is not None:
                hub_session, target_hostname, target_port = hub_target
                link_net = docker_client.networks.create(
                    f"ge-team-link-{short_id}",
                    driver="bridge",
                    internal=True,
                )
                try:
                    hub_ip, link_gw = hub_session._attach_link_network(link_net)
                except Exception:
                    with contextlib.suppress(Exception):
                        link_net.remove()
                    raise
                hub_link = _HubLink(
                    hub=hub_session,
                    hub_hostname=target_hostname,
                    hub_port=target_port,
                    network=link_net,
                    hub_ip=hub_ip,
                    gateway_ip=link_gw,
                )

            external_domains, external_cidrs = _split_external_targets(policy, hub_link)
            needs_egress = _policy_needs_egress(
                policy, external_domains, external_cidrs
            )

            extra_hosts: dict[str, str] = {hub_hostname: "127.0.0.1"}
            if hub_link is not None:
                extra_hosts[hub_link.hub_hostname] = hub_link.hub_ip

            if needs_egress:
                egress_net = docker_client.networks.create(
                    f"ge-team-egress-{short_id}",
                    driver="bridge",
                    internal=False,
                )
                egress_gateway = _network_gateway(egress_net)
                primary_network = egress_net.name
            elif hub_link is not None:
                primary_network = hub_link.network.name
            else:
                primary_network = "none"

            owner = docker_client.containers.run(
                image=sidecar_image,
                name=f"ge-team-netns-{short_id}",
                entrypoint=["/opt/egress-sidecar/entrypoint.sh"],
                init=True,
                detach=True,
                network=primary_network,
                cap_drop=["ALL"],
                cap_add=["NET_ADMIN", "NET_RAW"],
                extra_hosts=extra_hosts,
                environment={"EGRESS_CONTROL_INITIAL_NETWORK_MODE": "no-network"},
                # Same netns-sidecar bounds as source_network.BuildNetwork._container.
                mem_limit="256m",
                pids_limit=64,
            )

            if needs_egress and hub_link is not None:
                hub_link.network.connect(owner)

            _wait_sidecar_ready(owner)

            session = GeDockerSession(
                client=self,
                docker_client=docker_client,
                container=None,
                owner=owner,
                short_id=short_id,
                hub_hostname=hub_hostname,
                egress_network=egress_net,
                egress_gateway=egress_gateway,
                hub_link=hub_link,
                timeout=config.timeout_secs,
            )
            session._apply_policy_to_owner(policy)

            create_kwargs: dict[str, Any] = {
                "image": image,
                "name": f"ge-team-box-{short_id}",
                "entrypoint": ["tail", "-f", "/dev/null"],
                "command": [],
                "detach": True,
                "stdin_open": True,
                "tty": False,
                "mem_limit": f"{config.memory_mb}m",
                "cpu_quota": int(config.cpu * 100_000),
                "cpu_period": 100_000,
                "network_mode": f"container:{owner.id}",
                "cap_drop": ["NET_ADMIN", "NET_RAW"],
            }
            if config.env_vars:
                create_kwargs["environment"] = dict(config.env_vars)
            if config.backend_options:
                for key, value in config.backend_options.items():
                    if key in _ALLOWED_BACKEND_OPTIONS:
                        create_kwargs[key] = value

            container = docker_client.containers.run(**create_kwargs)
            session._container = container
            session._sandbox = _ProviderStateProxy(container)
            return session
        except Exception as exc:
            _cleanup_partial(
                container=container,
                owner=owner,
                egress_net=egress_net,
                hub_link=hub_link,
            )
            if isinstance(exc, SandboxCreationError):
                raise
            raise SandboxCreationError(
                f"Failed to create ge-docker sandbox: {exc}",
                backend=BACKEND_NAME,
                op="create",
            ) from exc

    def _ensure_image(self, image: str) -> None:
        _, _, SandboxCreationError, _, _ = _sdk_exceptions()
        try:
            self._client.images.get(image)
        except Exception:
            try:
                self._client.images.pull(image)
            except Exception as exc:
                raise SandboxCreationError(
                    f"Failed to pull Docker image '{image}': {exc}",
                    backend=BACKEND_NAME,
                    op="create",
                ) from exc

    def _build(self, dockerfile: str, context_dir: str | None) -> str:
        """Build *dockerfile* with BuildKit (`docker buildx build`) and cache its ID."""
        _, _, SandboxCreationError, _, _ = _sdk_exceptions()
        context = context_dir or os.path.dirname(dockerfile)
        key = (os.path.abspath(dockerfile), os.path.abspath(context))
        with self._build_lock:
            cached = self._built_images.get(key)
            if cached:
                return cached
            try:
                with tempfile.TemporaryDirectory(prefix="ge-docker-build-") as td:
                    iid_file = pathlib.Path(td) / "image.iid"
                    subprocess.run(
                        [
                            "docker",
                            "buildx",
                            "build",
                            "--load",
                            "--iidfile",
                            str(iid_file),
                            "-f",
                            dockerfile,
                            context,
                        ],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    image_id = iid_file.read_text(encoding="utf-8").strip()
            except Exception as exc:
                raise SandboxCreationError(
                    f"Failed to build Docker image from '{dockerfile}': {exc}",
                    backend=BACKEND_NAME,
                    op="build",
                ) from exc
            if not image_id:
                raise SandboxCreationError(
                    f"BuildKit returned empty image ID for '{dockerfile}'",
                    backend=BACKEND_NAME,
                    op="build",
                )
            self._built_images[key] = image_id
            return image_id


def _split_external_targets(
    policy: Any, hub_link: _HubLink | None
) -> tuple[list[str], list[str]]:
    if policy.mode != "allowlist":
        return [], []
    hub_host = hub_link.hub_hostname if hub_link is not None else None
    domains = [d for d in policy.domains if d != hub_host]
    cidrs = list(policy.cidrs)
    return domains, cidrs


def _policy_needs_egress(
    policy: Any, external_domains: list[str], external_cidrs: list[str]
) -> bool:
    if policy.mode == "public":
        return True
    if policy.mode == "allowlist":
        return bool(external_domains or external_cidrs)
    return False


def _cleanup_partial(
    *,
    container: Any,
    owner: Any,
    egress_net: Any,
    hub_link: _HubLink | None,
) -> None:
    if container is not None:
        with contextlib.suppress(Exception):
            container.remove(force=True)
    if owner is not None:
        with contextlib.suppress(Exception):
            owner.remove(force=True)
    if hub_link is not None:
        with contextlib.suppress(Exception):
            hub_link.hub._detach_link_network(hub_link.network)
        with contextlib.suppress(Exception):
            hub_link.network.remove()
    if egress_net is not None:
        with contextlib.suppress(Exception):
            egress_net.remove()


class GeDockerSession:
    """One isolated Docker container backed by a dedicated egress sidecar netns."""

    def __init__(
        self,
        *,
        client: GeDockerClient,
        docker_client: Any,
        container: Any,
        owner: Any,
        short_id: str,
        hub_hostname: str,
        egress_network: Any,
        egress_gateway: str | None,
        hub_link: _HubLink | None,
        timeout: int,
    ) -> None:
        self._backend_client = client
        self._docker_client = docker_client
        self._container = container
        self._owner = owner
        self._short_id = short_id
        self._hub_hostname = hub_hostname
        self._egress_network = egress_network
        self._egress_gateway = egress_gateway
        self._hub_link = hub_link
        self._timeout = timeout
        self._policy_lock = threading.Lock()
        self._attached_links: dict[str, tuple[Any, str | None]] = {}
        self._exposed_port: int | None = None
        self._current_policy: Any = None
        self._alive = True
        self._sandbox = (
            _ProviderStateProxy(container) if container is not None else None
        )

    @property
    def provider_resource_id(self) -> str | None:
        value = getattr(self._container, "id", None)
        return str(value) if value is not None else None

    def expose_port(self, port: int) -> Any:
        from bespokelabs.sandbox.types import ExposedPort

        self._exposed_port = port
        self._seed_hub_runtime()
        self._backend_client._register_exposed_hub(self, self._hub_hostname, port)
        return ExposedPort(
            port=port,
            url=f"http://{self._hub_hostname}:{port}",
            headers={},
        )

    def _seed_hub_runtime(self) -> None:
        """Copy the pre-baked `/opt/multi-agent-harness` runtime into the hub
        container before `TeamEnvironment._install_runtime()` runs, so trials
        do not fetch `uv`, Python 3.12, or hub wheels from the internet."""
        if self._container is None:
            return
        raw_path = os.environ.get("GE_TEAM_HUB_RUNTIME_TAR", _DEFAULT_HUB_RUNTIME_TAR)
        if not raw_path:
            return
        tar_path = pathlib.Path(raw_path)
        if not tar_path.is_file():
            return
        with tar_path.open("rb") as archive:
            self._container.put_archive("/", archive)

    def _disconnect_none_unlocked(self) -> None:
        """Detach Docker's exclusive `none` network before connecting any bridge."""
        if self._owner is None:
            return
        self._owner.reload()
        attached = set(
            (
                (self._owner.attrs.get("NetworkSettings") or {}).get("Networks") or {}
            ).keys()
        )
        if "none" in attached:
            self._docker_client.networks.get("none").disconnect(self._owner)

    def _attach_link_network(self, link_net: Any) -> tuple[str, str | None]:
        with self._policy_lock:
            if not self._alive or self._owner is None:
                raise RuntimeError("cannot attach agent link to destroyed hub")
            self._disconnect_none_unlocked()
            link_net.connect(self._owner)
            hub_ip = _container_ip_on_network(self._owner, link_net.name)
            link_gw = _network_gateway(link_net)
            self._attached_links[link_net.name] = (link_net, link_gw)
            if self._current_policy is not None:
                self._apply_bypass_unlocked()
            return hub_ip, link_gw

    def _detach_link_network(self, link_net: Any) -> None:
        with self._policy_lock:
            self._attached_links.pop(link_net.name, None)
            if self._owner is not None:
                with contextlib.suppress(Exception):
                    link_net.disconnect(self._owner, force=True)

    def set_network(self, policy: Any) -> None:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            with self._policy_lock:
                self._apply_policy_to_owner(policy)
        except Exception as exc:
            raise SandboxExecutionError(
                f"ge-docker set_network failed: {exc}",
                backend=BACKEND_NAME,
                op="set_network",
            ) from exc

    def _ensure_egress_attached_unlocked(self, need: bool) -> None:
        if self._owner is None:
            return
        self._owner.reload()
        attached = set(
            (
                (self._owner.attrs.get("NetworkSettings") or {}).get("Networks") or {}
            ).keys()
        )
        if need:
            if self._egress_network is None:
                self._egress_network = self._docker_client.networks.create(
                    f"ge-team-egress-{self._short_id}",
                    driver="bridge",
                    internal=False,
                )
                self._egress_gateway = _network_gateway(self._egress_network)
            if self._egress_network.name not in attached:
                if "none" in attached:
                    self._docker_client.networks.get("none").disconnect(self._owner)
                self._egress_network.connect(self._owner)
        else:
            if (
                self._egress_network is not None
                and self._egress_network.name in attached
            ):
                self._egress_network.disconnect(self._owner)

    def _apply_bypass_unlocked(self) -> None:
        if self._owner is None:
            return
        bypass_args: list[str] = []
        if self._hub_link is not None:
            bypass_args.append(f"{self._hub_link.hub_ip}/32")
            if self._hub_link.gateway_ip:
                bypass_args.append(f"!{self._hub_link.gateway_ip}")
        if self._egress_gateway:
            bypass_args.append(f"!{self._egress_gateway}")
        for _, gw in self._attached_links.values():
            if gw:
                bypass_args.append(f"!{gw}")
        deduped = list(dict.fromkeys(bypass_args))
        _run_sidecar_cmd(self._owner, ["network-policy", "bypass", *deduped])
        if self._hub_link is not None:
            rules = _hub_port_nft_ruleset(
                self._hub_link.hub_ip, self._hub_link.hub_port
            )
            _run_sidecar_cmd(
                self._owner,
                ["nft", "--file", "-"],
                stdin_bytes=rules.encode("utf-8"),
            )

    def _apply_policy_to_owner(self, policy: Any) -> None:
        if self._owner is None:
            raise RuntimeError("sidecar netns owner is missing")
        external_domains, external_cidrs = _split_external_targets(
            policy, self._hub_link
        )
        needs_egress = _policy_needs_egress(policy, external_domains, external_cidrs)
        self._ensure_egress_attached_unlocked(needs_egress)
        self._apply_bypass_unlocked()

        if policy.mode == "public":
            _run_sidecar_cmd(
                self._owner,
                ["network-policy", "deny", *_PRIVATE_DENY_CIDRS],
            )
        elif policy.mode == "none" or not (external_domains or external_cidrs):
            _run_sidecar_cmd(self._owner, ["network-policy", "deny-all"])
        else:
            targets = [*external_domains, *external_cidrs]
            _run_sidecar_cmd(self._owner, ["network-policy", "allow", *targets])

        self._current_policy = policy

    def execute_code(self, code: str, language: str = "python") -> Any:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            return self._exec_with_timeout([language, "-c", code])
        except SandboxExecutionError:
            raise
        except Exception as exc:
            raise SandboxExecutionError(
                f"ge-docker code execution failed: {exc}",
                backend=BACKEND_NAME,
                op="execute_code",
            ) from exc

    def execute_command(self, command: str, args: list[str] | None = None) -> Any:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            if args:
                cmd = [command, *args]
            else:
                shell_dispatch = (
                    "if command -v bash >/dev/null 2>&1; "
                    'then exec bash -c "$1"; else exec sh -c "$1"; fi'
                )
                cmd = ["/bin/sh", "-c", shell_dispatch, "_", command]
            return self._exec_with_timeout(cmd)
        except SandboxExecutionError:
            raise
        except Exception as exc:
            raise SandboxExecutionError(
                f"ge-docker command execution failed: {exc}",
                backend=BACKEND_NAME,
                op="execute_command",
            ) from exc

    def list_files(self, path: str = "/") -> list[Any]:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            return self._list_files_find(path)
        except SandboxExecutionError:
            return self._list_files_ls(path)

    def _list_files_find(self, path: str) -> list[Any]:
        from bespokelabs.sandbox.types import FileInfo

        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        result = self._container.exec_run(
            ["find", path, "-maxdepth", "1", "-printf", "%y %s %P\n"],
            demux=True,
        )
        stdout_bytes, stderr_bytes = result.output
        if result.exit_code != 0:
            stderr = (stderr_bytes or b"").decode(errors="replace")
            raise SandboxExecutionError(
                f"ge-docker list_files failed: find exited {result.exit_code}\n"
                f"stderr={stderr}"
            )
        stdout = (stdout_bytes or b"").decode(errors="replace")
        files: list[FileInfo] = []
        for raw_line in stdout.strip().splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split(" ", 2)
            if len(parts) < 3 or not parts[2]:
                continue
            file_type, size_str, name = parts
            files.append(
                FileInfo(
                    path=f"{path.rstrip('/')}/{name}",
                    is_dir=(file_type == "d"),
                    size=int(size_str) if size_str.isdigit() else None,
                )
            )
        return files

    def _list_files_ls(self, path: str) -> list[Any]:
        from bespokelabs.sandbox.types import FileInfo

        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        result = self._container.exec_run(["ls", "-1F", path], demux=True)
        stdout_bytes, stderr_bytes = result.output
        if result.exit_code != 0:
            stderr = (stderr_bytes or b"").decode(errors="replace")
            raise SandboxExecutionError(
                f"ge-docker list_files failed: ls exited {result.exit_code}\n"
                f"stderr={stderr}"
            )
        stdout = (stdout_bytes or b"").decode(errors="replace")
        files: list[FileInfo] = []
        for raw_line in stdout.strip().splitlines():
            line = raw_line.strip()
            if not line:
                continue
            is_dir = line.endswith("/")
            name = line.rstrip("*/=>@|")
            files.append(FileInfo(path=f"{path.rstrip('/')}/{name}", is_dir=is_dir))
        return files

    def read_file(self, path: str) -> bytes:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            stream, _ = self._container.get_archive(path)
            tar_bytes = b"".join(stream)
            with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
                member = tar.getmembers()[0]
                f = tar.extractfile(member)
                if f is None:
                    raise SandboxExecutionError(
                        f"ge-docker read_file: '{path}' is not a regular file"
                    )
                return f.read()
        except SandboxExecutionError:
            raise
        except Exception as exc:
            raise SandboxExecutionError(f"ge-docker read_file failed: {exc}") from exc

    def write_file(self, path: str, content: bytes | str) -> None:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            data = content if isinstance(content, bytes) else content.encode()
            self._put_file(path, data)
        except Exception as exc:
            raise SandboxExecutionError(f"ge-docker write_file failed: {exc}") from exc

    def upload_file(self, local_path: str, remote_path: str) -> None:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            data = pathlib.Path(local_path).read_bytes()
            self._put_file(remote_path, data)
        except Exception as exc:
            raise SandboxExecutionError(f"ge-docker upload_file failed: {exc}") from exc

    def download_file(self, remote_path: str, local_path: str) -> None:
        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            content = self.read_file(remote_path)
            pathlib.Path(local_path).write_bytes(content)
        except SandboxExecutionError:
            raise
        except Exception as exc:
            raise SandboxExecutionError(
                f"ge-docker download_file failed: {exc}"
            ) from exc

    def snapshot(self) -> Any:
        from bespokelabs.sandbox.types import SnapshotInfo

        _, _, _, SandboxExecutionError, _ = _sdk_exceptions()
        try:
            result = self._container.commit()
            return SnapshotInfo(snapshot_id=result.id, backend=BACKEND_NAME)
        except Exception as exc:
            raise SandboxExecutionError(f"ge-docker snapshot failed: {exc}") from exc

    def session_state(self) -> dict[str, Any]:
        return {
            "container_id": self._container.id if self._container else None,
            "owner_id": self._owner.id if self._owner else None,
            "short_id": self._short_id,
            "hub_hostname": self._hub_hostname,
            "timeout": self._timeout,
        }

    def destroy(self) -> None:
        self._alive = False
        if self._exposed_port is not None:
            self._backend_client._unregister_hub(self._hub_hostname)
        if self._container is not None:
            with contextlib.suppress(Exception):
                self._container.remove(force=True)
            self._container = None
        if self._owner is not None:
            with contextlib.suppress(Exception):
                self._owner.remove(force=True)
            self._owner = None
        if self._hub_link is not None:
            with contextlib.suppress(Exception):
                self._hub_link.hub._detach_link_network(self._hub_link.network)
            with contextlib.suppress(Exception):
                self._hub_link.network.remove()
            self._hub_link = None
        if self._egress_network is not None:
            with contextlib.suppress(Exception):
                self._egress_network.remove()
            self._egress_network = None
        # Clean up any orphaned link networks if hub is destroyed before an agent
        for net, _ in list(self._attached_links.values()):
            with contextlib.suppress(Exception):
                net.remove()
        self._attached_links.clear()

    def _exec_with_timeout(self, cmd: list[str]) -> Any:
        from bespokelabs.sandbox.types import SandboxResult

        wrapped = ["timeout", str(self._timeout), *cmd]
        result = self._container.exec_run(wrapped, demux=True)
        stdout, stderr = result.output
        exit_code = result.exit_code or 0
        if exit_code == 124:
            return SandboxResult(
                stdout=(stdout or b"").decode(errors="replace"),
                stderr=f"Execution timed out after {self._timeout}s",
                exit_code=124,
            )
        return SandboxResult(
            stdout=(stdout or b"").decode(errors="replace"),
            stderr=(stderr or b"").decode(errors="replace"),
            exit_code=exit_code,
        )

    def _put_file(self, remote_path: str, data: bytes) -> None:
        dir_path = os.path.dirname(remote_path) or "/"
        file_name = os.path.basename(remote_path)
        if dir_path != "/":
            self._container.exec_run(["mkdir", "-p", dir_path])
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name=file_name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        self._container.put_archive(dir_path, buf)


def register_ge_docker_backend() -> None:
    """Register `ge-docker` in `bespokelabs.sandbox.backends.BACKENDS`."""
    from bespokelabs.sandbox.backends import BACKENDS

    BACKENDS[BACKEND_NAME] = GeDockerClient
