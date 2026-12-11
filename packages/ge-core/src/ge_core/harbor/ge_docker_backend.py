"""Isolated Docker sandbox backend (`ge-docker`) for multi-agent-harness teams."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import pathlib
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from typing import Any

from bespokelabs.sandbox.backends import BACKENDS
from bespokelabs.sandbox.backends.docker import (
    _DEFAULT_IMAGE,
    DockerClient,
    DockerSession,
)
from bespokelabs.sandbox.exceptions import (
    SandboxCreationError,
    SandboxExecutionError,
    SandboxNotFoundError,
)
from bespokelabs.sandbox.types import (
    ExposedPort,
    NetworkPolicy,
    SandboxConfig,
    SnapshotInfo,
)

from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.harbor.team_environment import GE_DOCKER_BACKEND_NAME

BACKEND_NAME = GE_DOCKER_BACKEND_NAME
_HUB_HOST_SUFFIX = ".ge.internal"
_SIDECAR_READY_MARKER = "harbor-docker-egress-control-sidecar ready:"
# Matches Harbor's DockerEnvironment._wait_until_egress_sidecar_ready
# default timeout (harbor/environments/docker/docker.py:1565, timeout_sec=60).
_SIDECAR_READY_TIMEOUT_SEC: float = 60.0
_HUB_PORT_TABLE = "ge_team_hub_port"
_HUB_SECRET_DIR = "/run/multi-agent-harness"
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


def _wait_sidecar_ready(owner: Any, *, timeout: float | None = None) -> None:
    """Wait on the sidecar log stream until ready arrives or *timeout* expires."""
    effective_timeout = _SIDECAR_READY_TIMEOUT_SEC if timeout is None else timeout
    done = threading.Event()
    stream_lock = threading.Lock()
    stream_ref: list[Any] = []
    cancelled = False
    chunks: list[str] = []
    ready = False
    stream_error: list[BaseException] = []

    def _close_stream(stream: Any) -> None:
        """Best-effort close of a Docker log stream."""
        close_fn = getattr(stream, "close", None)
        if callable(close_fn):
            with contextlib.suppress(Exception):
                close_fn()

    def _consume() -> None:
        """Open and read the log stream until ready, EOF, error, or cancellation."""
        nonlocal ready
        try:
            stream = owner.logs(stream=True, follow=True)
            with stream_lock:
                if cancelled:
                    _close_stream(stream)
                    return
                stream_ref.append(stream)
            for chunk in stream:
                text = (
                    chunk.decode("utf-8", errors="replace")
                    if isinstance(chunk, bytes)
                    else str(chunk)
                )
                chunks.append(text)
                if _SIDECAR_READY_MARKER in "".join(chunks):
                    ready = True
                    return
        except BaseException as exc:  # noqa: BLE001
            stream_error.append(exc)
        finally:
            done.set()

    reader = threading.Thread(target=_consume, daemon=True)
    reader.start()
    try:
        finished = done.wait(timeout=effective_timeout)
    finally:
        with stream_lock:
            cancelled = True
            active = stream_ref[0] if stream_ref else None
        if active is not None:
            _close_stream(active)
    if not finished:
        if active is not None:
            reader.join(timeout=1.0)
        buf = "".join(chunks)
        raise RuntimeError(
            f"egress sidecar did not become ready within {effective_timeout:g}s: "
            f"{buf[-400:]}"
        )
    if ready:
        return
    if stream_error:
        raise RuntimeError(
            f"egress sidecar log stream failed before ready: {stream_error[0]}"
        ) from stream_error[0]
    buf = "".join(chunks)
    raise RuntimeError(f"egress sidecar exited before ready: {buf[-400:]}")


def _run_sidecar_cmd(
    owner: Any, cmd: list[str], *, stdin_bytes: bytes | None = None
) -> str:
    """Run a control command inside the netns-owner sidecar and fail closed on error."""
    if stdin_bytes is not None:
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
    """Build an in-netns nftables ruleset permitting only TCP *port* on *hub_ip*."""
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


def _split_external_targets(
    policy: NetworkPolicy, hub_link: _HubLink | None
) -> tuple[list[str], list[str]]:
    """Return external allowlist domains (excluding the internal hub) and CIDRs."""
    if policy.mode != "allowlist":
        return [], []
    hub_host = hub_link.hub_hostname if hub_link is not None else None
    return [d for d in policy.domains if d != hub_host], list(policy.cidrs)


def _policy_needs_egress(
    policy: NetworkPolicy, external_domains: list[str], external_cidrs: list[str]
) -> bool:
    """Return True when *policy* requires an outbound internet bridge."""
    if policy.mode == "public":
        return True
    return policy.mode == "allowlist" and bool(external_domains or external_cidrs)


def _cleanup_partial(
    *,
    container: Any,
    owner: Any,
    egress_net: Any,
    hub_link: _HubLink | None,
    docker_client: Any = None,
    box_name: str | None = None,
) -> None:
    """Best-effort teardown of partially created sandbox containers and networks."""
    if container is not None:
        with contextlib.suppress(Exception):
            container.remove(force=True, v=True)
    elif docker_client is not None and box_name:
        with contextlib.suppress(Exception):
            docker_client.containers.get(box_name).remove(force=True, v=True)
    if owner is not None:
        with contextlib.suppress(Exception):
            owner.remove(force=True)
    if hub_link is not None:
        if hub_link.hub is not None:
            with contextlib.suppress(Exception):
                hub_link.hub._detach_link_network(hub_link.network)
        with contextlib.suppress(Exception):
            hub_link.network.remove()
    if egress_net is not None:
        with contextlib.suppress(Exception):
            egress_net.remove()


@dataclass(frozen=True)
class _HubLink:
    """Per-agent `--internal` bridge connecting one agent netns to the hub netns."""

    hub: GeDockerSession | None
    hub_hostname: str
    hub_port: int
    network: Any
    hub_ip: str
    gateway_ip: str | None


class _ProviderStateProxy:
    """Lightweight handle surfaced to `sandbox_status()` via `provider_handle()`."""

    def __init__(self, container: Any) -> None:
        """Wrap *container* for live state inspection."""
        self._container = container

    @property
    def state(self) -> str:
        """Return the container's normalized lifecycle state."""
        try:
            self._container.reload()
            status = str(self._container.status or "").lower()
        except Exception:  # noqa: BLE001
            return "not_found"
        return "stopped" if status in ("exited", "dead") else status


class GeDockerClient(DockerClient):
    """Isolated Docker sandbox factory subclassing upstream `DockerClient`."""

    network_modes = frozenset({"public", "none", "allowlist"})

    def __init__(self, *, sidecar_image: str | None = None) -> None:
        """Initialize the Docker SDK client and team session registry."""
        super().__init__()
        self._state_lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._built_images: dict[tuple[str, str], str] = {}
        self._exposed_hubs: dict[str, tuple[GeDockerSession, int]] = {}
        self._sidecar_image_override = sidecar_image

    def _resolve_sidecar_image(self) -> str:
        """Return the local image ID of the pre-staged egress-control sidecar."""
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
        """Record an exposed hub session so subsequent agents attach to it."""
        with self._state_lock:
            self._exposed_hubs[hostname] = (hub, port)

    def _unregister_hub(self, hostname: str) -> None:
        """Remove *hostname* from the active hub registry on teardown."""
        with self._state_lock:
            self._exposed_hubs.pop(hostname, None)

    def _find_hub_for_policy(
        self, policy: NetworkPolicy | None
    ) -> tuple[GeDockerSession, str, int] | None:
        """Resolve the live hub session targeted by *policy*, or None."""
        with self._state_lock:
            if not self._exposed_hubs:
                return None
            if policy is not None and policy.mode == "allowlist":
                for domain in policy.domains:
                    match = self._exposed_hubs.get(domain)
                    if match is not None and match[0]._alive:
                        return match[0], domain, match[1]
            for hostname, (hub, port) in reversed(list(self._exposed_hubs.items())):
                if hub._alive:
                    return hub, hostname, port
            return None

    def resume(self, data: dict[str, Any]) -> GeDockerSession:
        """Reattach to a running `ge-docker` container from serialized state."""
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
            with contextlib.suppress(Exception):
                owner = client.containers.get(owner_id)
        egress_network = None
        egress_net_name = data.get("egress_network_name")
        if egress_net_name:
            with contextlib.suppress(Exception):
                egress_network = client.networks.get(egress_net_name)
        hub_link: _HubLink | None = None
        raw_link = data.get("hub_link")
        if isinstance(raw_link, dict) and raw_link.get("network_name"):
            link_net = None
            with contextlib.suppress(Exception):
                link_net = client.networks.get(raw_link["network_name"])
            if link_net is not None:
                hub_link = _HubLink(
                    hub=None,
                    hub_hostname=str(raw_link.get("hub_hostname") or ""),
                    hub_port=int(raw_link.get("hub_port") or 0),
                    network=link_net,
                    hub_ip=str(raw_link.get("hub_ip") or ""),
                    gateway_ip=raw_link.get("gateway_ip"),
                )
        session = GeDockerSession(
            client=self,
            docker_client=client,
            container=container,
            owner=owner,
            short_id=str(data.get("short_id") or container.id[:12]),
            hub_hostname=str(data.get("hub_hostname") or ""),
            egress_network=egress_network,
            egress_gateway=data.get("egress_gateway"),
            hub_link=hub_link,
            timeout=int(data.get("timeout", 600)),
        )
        for link_name, link_gw in (data.get("attached_links") or {}).items():
            with contextlib.suppress(Exception):
                net = client.networks.get(link_name)
                session._attached_links[link_name] = (net, link_gw)
        exposed_port = data.get("exposed_port")
        if (
            isinstance(exposed_port, int)
            and not isinstance(exposed_port, bool)
            and session._hub_hostname
        ):
            session._exposed_port = exposed_port
            self._register_exposed_hub(session, session._hub_hostname, exposed_port)
        return session

    def create(self, config: SandboxConfig) -> GeDockerSession:
        """Create an isolated netns-owner sidecar and workload container."""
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
        box_name: str | None = None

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
                        hub_session._detach_link_network(link_net)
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
            if hub_link is None:
                # Separate mount excludes hub secrets from Harbor state/files.
                create_kwargs["volumes"] = [_HUB_SECRET_DIR]

            box_name = create_kwargs["name"]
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
                docker_client=docker_client,
                box_name=box_name,
            )
            if isinstance(exc, SandboxCreationError):
                raise
            raise SandboxCreationError(
                f"Failed to create ge-docker sandbox: {exc}",
                backend=BACKEND_NAME,
                op="create",
            ) from exc

    def _build(self, dockerfile: str, context_dir: str | None) -> str:
        """Build *dockerfile* with BuildKit and cache by resolved path.

        Every `image_policy = "on_demand"` task (the only tasks that declare
        `[metadata.ge.build_network]`) is built through `TaskImageBuilder` and
        `BuildNetwork` inside `GeTeamEnvironment.start()` (for both
        `TeamEnvironment` and separate-verifier `SandboxMember`) and propagated
        onto `hub` and every agent before `super().start(force_build=False)`, so
        `SandboxMember` uses the prebuilt image and never reaches `_build()`.
        This fallback only runs for non-`on_demand` ad-hoc Dockerfile builds.
        """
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


class GeDockerSession(DockerSession):
    """Isolated Docker container session subclassing upstream `DockerSession`."""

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
        """Bind a workload container and its netns-owner sidecar resources."""
        super().__init__(container=container, timeout=timeout)
        self._container: Any = container
        self._backend_client = client
        self._docker_client = docker_client
        self._owner = owner
        self._short_id = short_id
        self._hub_hostname = hub_hostname
        self._egress_network = egress_network
        self._egress_gateway = egress_gateway
        self._hub_link = hub_link
        self._policy_lock = threading.Lock()
        self._attached_links: dict[str, tuple[Any, str | None]] = {}
        self._exposed_port: int | None = None
        self._current_policy: NetworkPolicy | None = None
        self._alive = True
        self._sandbox = (
            _ProviderStateProxy(container) if container is not None else None
        )

    def expose_port(self, port: int) -> ExposedPort:
        """Seed pre-baked hub runtime if present and expose *port* internally."""
        self._exposed_port = port
        self._seed_hub_runtime()
        self._backend_client._register_exposed_hub(self, self._hub_hostname, port)
        return ExposedPort(
            port=port,
            url=f"http://{self._hub_hostname}:{port}",
            headers={},
        )

    def _seed_hub_runtime(self) -> None:
        """Extract the pre-baked `/opt/multi-agent-harness` tar into the hub."""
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
        """Connect this hub's netns sidecar to an agent's `--internal` link."""
        with self._policy_lock:
            if not self._alive or self._owner is None:
                raise RuntimeError("cannot attach agent link to destroyed hub")
            self._disconnect_none_unlocked()
            link_net.connect(self._owner)
            try:
                hub_ip = _container_ip_on_network(self._owner, link_net.name)
                link_gw = _network_gateway(link_net)
                self._attached_links[link_net.name] = (link_net, link_gw)
                if self._current_policy is not None:
                    self._apply_bypass_unlocked()
            except Exception:
                self._attached_links.pop(link_net.name, None)
                with contextlib.suppress(Exception):
                    link_net.disconnect(self._owner, force=True)
                raise
            return hub_ip, link_gw

    def _detach_link_network(self, link_net: Any) -> None:
        """Disconnect this hub's netns sidecar from *link_net* on agent teardown."""
        with self._policy_lock:
            self._attached_links.pop(link_net.name, None)
            if self._owner is not None:
                with contextlib.suppress(Exception):
                    link_net.disconnect(self._owner, force=True)

    def set_network(self, policy: NetworkPolicy) -> None:
        """Replace the running sandbox's in-netns egress policy."""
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
        """Attach or detach this session's dedicated outbound bridge."""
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
        elif self._egress_network is not None and self._egress_network.name in attached:
            self._egress_network.disconnect(self._owner)

    def _apply_bypass_unlocked(self) -> None:
        """Update sidecar bypass rules (hub `/32`, `!gateway`) and hub-port nft."""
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

    def _apply_policy_to_owner(self, policy: NetworkPolicy) -> None:
        """Apply *policy* to the netns-owner sidecar via `network-policy`."""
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

    def snapshot(self) -> SnapshotInfo:
        """Commit the workload container and tag the snapshot as `ge-docker`."""
        try:
            result = self._container.commit()
            return SnapshotInfo(snapshot_id=result.id, backend=BACKEND_NAME)
        except Exception as exc:
            raise SandboxExecutionError(f"ge-docker snapshot failed: {exc}") from exc

    def session_state(self) -> dict[str, Any]:
        """Serialize reattachable identifiers and network ownership for this session."""
        hub_link_state: dict[str, Any] | None = None
        if self._hub_link is not None:
            hub_link_state = {
                "network_name": self._hub_link.network.name,
                "hub_hostname": self._hub_link.hub_hostname,
                "hub_port": self._hub_link.hub_port,
                "hub_ip": self._hub_link.hub_ip,
                "gateway_ip": self._hub_link.gateway_ip,
            }
        return {
            "container_id": self._container.id if self._container else None,
            "owner_id": self._owner.id if self._owner else None,
            "short_id": self._short_id,
            "hub_hostname": self._hub_hostname,
            "exposed_port": self._exposed_port,
            "egress_network_name": (
                self._egress_network.name if self._egress_network is not None else None
            ),
            "egress_gateway": self._egress_gateway,
            "hub_link": hub_link_state,
            "attached_links": {
                name: gw for name, (_net, gw) in self._attached_links.items()
            },
            "timeout": self._timeout,
        }

    def destroy(self) -> None:
        """Remove workload, netns-owner sidecar, and per-session Docker networks."""
        self._alive = False
        if self._exposed_port is not None:
            self._backend_client._unregister_hub(self._hub_hostname)
        try:
            if self._container is not None:
                try:
                    self._container.remove(force=True, v=True)
                except Exception as exc:
                    if exc.__class__.__name__ != "NotFound":
                        raise
                self._container = None
        finally:
            if self._owner is not None:
                with contextlib.suppress(Exception):
                    self._owner.remove(force=True)
                self._owner = None
            if self._hub_link is not None:
                if self._hub_link.hub is not None:
                    with contextlib.suppress(Exception):
                        self._hub_link.hub._detach_link_network(self._hub_link.network)
                with contextlib.suppress(Exception):
                    self._hub_link.network.remove()
                self._hub_link = None
            if self._egress_network is not None:
                with contextlib.suppress(Exception):
                    self._egress_network.remove()
                self._egress_network = None
            for net, _ in list(self._attached_links.values()):
                with contextlib.suppress(Exception):
                    net.remove()
            self._attached_links.clear()


def register_ge_docker_backend() -> None:
    """Register `ge-docker` in `bespokelabs.sandbox.backends.BACKENDS`."""
    BACKENDS[BACKEND_NAME] = GeDockerClient
