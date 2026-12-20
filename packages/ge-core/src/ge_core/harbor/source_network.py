"""Task-scoped build egress: packet enforcement around an allowlisted proxy."""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from ge_core.gcp_batch.egress import sidecar_local_name
from ge_core.harbor.host_companions import with_companions, with_platform_hosts
from ge_core.harbor.reviewed_hosts import (
    INSTALLER_HOSTS,
    REVIEWED_HOSTS,
    SHARED_STORAGE_HOSTS,
)
from ge_core.task_tree import TaskPath

_PORT = 3128
#: RUN steps' own proxy port when they are held to narrower hosts than the daemon.
_RUN_PORT = 3129
#: Where RUN steps' direct 80/443 and DNS land when a tool drops proxy variables
#: (`sudo wget` in cybench tasks, 2026-12-19); gost checks SNI, Host or queried name.
_SNI_PORT, _DNS_PORT = 3130, 5353
#: gost replays a cached answer whole, another client's DNS cookie too, which c-ares
#: (alpine curl) drops (2026-12-19, 15 s lookup hangs); a negative ttl stores nothing.
_NO_DNS_CACHE = "-1s"
#: gost 503s at 15 s without upstream headers, yet mirrors stall 26-30 s first. 120 s is
#: well past apt's 30 s, so apt gives up first; a string, as gost ignores a JSON number.
_HEADER_WAIT = "120s"
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}\Z")
_DENY4 = (
    "0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, "
    "172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24, "
    "192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3"
)


@dataclass(frozen=True)
class BuildNetworkPolicy:
    mode: str
    allowed_hosts: tuple[str, ...] = ()


def build_network_policy(raw: Any) -> BuildNetworkPolicy:
    from ge_core.harbor.image_sources import ImageSourceError

    prefix = "metadata.ge.build_network"
    if not isinstance(raw, dict) or set(raw) - {"mode", "allowed_hosts"}:
        raise ImageSourceError(f"{prefix}: an explicit supported policy is required")
    mode, hosts = raw.get("mode"), raw.get("allowed_hosts", [])
    if mode not in ("none", "allowlist") or not isinstance(hosts, list):
        raise ImageSourceError(f"{prefix}: invalid mode or allowed_hosts")
    if any(
        not isinstance(h, str) or len(h) > 253 or not _HOST.fullmatch(h) for h in hosts
    ):
        raise ImageSourceError(f"{prefix}: use exact lowercase public DNS hostnames")
    if len(hosts) > 128 or len(set(hosts)) != len(hosts):
        raise ImageSourceError(f"{prefix}: duplicate or excessive allowed_hosts")
    if (mode == "none" and hosts) or (mode == "allowlist" and not hosts):
        raise ImageSourceError(f"{prefix}: allowed_hosts must match the selected mode")
    return BuildNetworkPolicy(mode, tuple(hosts))


def read_build_network_policy(root: TaskPath) -> BuildNetworkPolicy:
    """The build network policy task.toml declares for source builds."""
    from ge_core.harbor.image_sources import ImageSourceError

    try:
        raw = tomllib.loads((root / "task.toml").read_text(encoding="utf-8"))
        policy = raw.get("metadata", {}).get("ge", {}).get("build_network")
    except (OSError, ValueError, AttributeError) as exc:
        raise ImageSourceError(
            "metadata.ge.build_network: cannot read build policy"
        ) from exc
    return build_network_policy(policy)


def registry_fetch_policy(images: dict[str, str]) -> BuildNetworkPolicy:
    """Allow only approved registries' public transport for immutable base fetches."""
    from ge_core.harbor.image_sources import ImageSourceError

    docker_hub = (
        "registry-1.docker.io",
        "auth.docker.io",
        "production.cloudflare.docker.com",
        "production.cloudfront.docker.com",
        "docker-images-prod.6aa30f8b08e16409b46e0173d6de2f56.r2.cloudflarestorage.com",
    )
    hosts: set[str] = set()
    for reference in images.values():
        host, separator, port = reference.split("/", 1)[0].partition(":")
        if host == "docker.io" and separator:
            raise ImageSourceError(
                "Docker Hub image references must omit explicit ports"
            )
        if separator and port not in ("80", "443"):
            raise ImageSourceError(
                "approved registry transport supports only ports 80 and 443"
            )
        hosts.update(docker_hub if host == "docker.io" else (host,))
    return build_network_policy(
        {
            "mode": "allowlist" if hosts else "none",
            "allowed_hosts": sorted(hosts),
        }
    )


def _with_installer_hosts(hosts: tuple[str, ...]) -> tuple[str, ...]:
    """*hosts*, then the reviewed setup hosts of each harness whose installer they name
    (job 08cdb18a); shared installer and storage hosts stay the task's to list."""
    named = set(hosts)
    shared = {*INSTALLER_HOSTS, *SHARED_STORAGE_HOSTS}
    downloads = (
        host
        for reviewed in REVIEWED_HOSTS.values()
        if named.intersection(reviewed.installers)
        for host in reviewed.setup
        if host not in shared
    )
    return tuple(dict.fromkeys([*hosts, *downloads]))


def _proxy_rules() -> str:
    return f"""table inet ge_build_proxy {{
 chain output {{
  type filter hook output priority -150; policy drop;
  ct state established,related accept
  ip daddr 127.0.0.11 udp dport 53 accept
  ip daddr {{ {_DENY4} }} counter reject
  ip6 daddr != 2000::/3 counter reject
  ip6 daddr {{ 2001::/23, 2001:db8::/32, 2002::/16 }} counter reject
  tcp dport {{ 80, 443 }} accept
 }}
 chain forward {{ type filter hook forward priority filter; policy drop; }}
}}
"""


def _builder_rules(proxy_ip: str | None, run_port: int = _PORT) -> str:
    """The daemon (output) reaches the daemon port; RUN workers (forward) theirs, and
    their direct web and DNS traffic is sent to the proxy's SNI and DNS listeners."""
    daemon = run = redirect = ""
    if proxy_ip is not None:
        ipaddress.IPv4Address(proxy_ip)
        daemon = f"ip daddr {proxy_ip} tcp dport {_PORT} accept"
        run = f"ip daddr {proxy_ip} tcp dport {run_port} accept"
    if proxy_ip is not None and run_port != _PORT:
        run += (
            f"\n  ip daddr {proxy_ip} tcp dport {_SNI_PORT} accept"
            f"\n  ip daddr {proxy_ip} udp dport {_DNS_PORT} accept"
        )
        redirect = f"""
 chain prerouting {{
  type nat hook prerouting priority dstnat; policy accept;
  udp dport 53 dnat ip to {proxy_ip}:{_DNS_PORT}
  ip daddr != {proxy_ip} tcp dport {{ 80, 443 }} dnat ip to {proxy_ip}:{_SNI_PORT}
 }}"""
    return f"""table inet ge_build_client {{{redirect}
 chain output {{
  type filter hook output priority -150; policy drop;
  {daemon}
 }}
 chain forward {{
  type filter hook forward priority filter; policy drop;
  ct state established,related accept
  {run}
 }}
}}
"""


class DockerCommand(Protocol):
    async def __call__(self, *args: str, timeout: float = 120) -> str: ...


class BuildNetwork:
    def __init__(
        self,
        name: str,
        root: Path,
        policy: BuildNetworkPolicy,
        run_policy: BuildNetworkPolicy | None = None,
        *,
        platform_hosts: bool = False,
    ) -> None:
        """`policy` is what the daemon may fetch, `run_policy` (if given) what RUN steps
        reach on their own port; `platform_hosts` marks a task image build."""
        self.name, self.root, self.policy = name, root, policy
        self.platform_hosts = platform_hosts
        self.run_policy = run_policy
        self.policy_root = root / "network-policy"
        self.proxy = name + "-proxy"
        self.owner = name + "-netns"
        self.network = name + "-network"
        self.proxy_url: str | None = None
        self.run_proxy_url: str | None = None

    def _approved_hosts(self, hosts: tuple[str, ...]) -> tuple[str, ...]:
        """A task image build adds the shared build hosts and its installers' downloads;
        a task whose network policy is `none` adds only the companions."""
        if self.platform_hosts:
            return with_platform_hosts(_with_installer_hosts(hosts))
        return with_companions(hosts)

    def _write_public_policy(self, name: str, content: str) -> None:
        path = self.policy_root / name
        path.write_text(content)
        path.chmod(0o644)

    async def start(self, command: DockerCommand) -> None:
        """Create the internal build network and, for an allowlist, the proxy whose
        build and RUN listeners allow their policy's hosts and those hosts' companions.
        """
        # The NET_ADMIN-only helper cannot bypass host-owner DAC permissions.
        # Only public policy is readable; the builder parent stays private.
        self.policy_root.mkdir(mode=0o755, exist_ok=True)
        self.policy_root.chmod(0o755)
        image = (
            await command(
                "image", "inspect", "--format", "{{.Id}}", sidecar_local_name()
            )
        ).strip()
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            raise RuntimeError(
                "source build requires the pre-staged trusted egress image"
            )
        await command("network", "create", "--internal", self.network)
        run_port = _RUN_PORT if self.run_policy is not None else _PORT
        if self.policy.mode == "allowlist":
            listeners = [("build", _PORT, self.policy)]
            if self.run_policy is not None:
                listeners.append(("run", _RUN_PORT, self.run_policy))
            # Fetch-only registry hosts get companions too: a registry's row names
            # the token and layer hosts its pulls are sent to (ghcr.io, quay.io, ...).
            direct = [
                {
                    "name": "run-sni",
                    "addr": f":{_SNI_PORT}",
                    "bypass": "run-approved",
                    "handler": {
                        "type": "sni",
                        "metadata": {"readTimeout": _HEADER_WAIT},
                    },
                    "listener": {"type": "tcp"},
                },
                # UDP only on purpose: a lookup falls back to TCP 53 only after a
                # truncated answer; a package host's A or AAAA answer fits one datagram.
                {
                    "name": "run-dns",
                    "addr": f":{_DNS_PORT}",
                    "bypass": "run-approved",
                    "handler": {"type": "dns", "metadata": {"ttl": _NO_DNS_CACHE}},
                    "listener": {"type": "dns", "metadata": {"mode": "udp"}},
                    "forwarder": {"nodes": [{"name": "dns", "addr": "127.0.0.11:53"}]},
                },
            ]
            config = {
                "services": [
                    {
                        "name": name,
                        "addr": f":{port}",
                        "bypass": name + "-approved",
                        "handler": {
                            "type": "http",
                            "metadata": {"readTimeout": _HEADER_WAIT},
                        },
                        "listener": {"type": "tcp"},
                    }
                    for name, port, _ in listeners
                ]
                + (direct if self.run_policy is not None else []),
                "bypasses": [
                    {
                        "name": name + "-approved",
                        "whitelist": True,
                        "matchers": list(self._approved_hosts(policy.allowed_hosts)),
                    }
                    for name, _, policy in listeners
                ],
                "log": {"level": "fatal"},
            }
            self._write_public_policy("build-proxy.json", json.dumps(config))
            self._write_public_policy("build-proxy.nft", _proxy_rules())
            await self._container(command, image, self.proxy)
            await command("exec", self.proxy, "nft", "-f", "/policy/build-proxy.nft")
            await command("network", "disconnect", "none", self.proxy)
            await command("network", "connect", "bridge", self.proxy)
            await command("network", "connect", self.network, self.proxy)
            proxy_ip = json.loads(
                await command(
                    "inspect",
                    "--format",
                    "{{json .NetworkSettings.Networks}}",
                    self.proxy,
                )
            )[self.network]["IPAddress"]
            ipaddress.IPv4Address(proxy_ip)
            self.proxy_url = f"http://{proxy_ip}:{_PORT}"
            self.run_proxy_url = f"http://{proxy_ip}:{run_port}"
            await command(
                "exec",
                "--detach",
                self.proxy,
                "/bin/gost",
                "-C",
                "/policy/build-proxy.json",
            )
            await command(
                "exec",
                self.proxy,
                "/bin/sh",
                "-c",
                'i=0; while [ "$i" -lt 100 ]; do '
                f"grep -q ':{_PORT:04X} .* 0A ' /proc/net/tcp /proc/net/tcp6 && "
                f"grep -q ':{run_port:04X} .* 0A ' /proc/net/tcp /proc/net/tcp6 && "
                + (
                    f"grep -q ':{_SNI_PORT:04X} .* 0A ' /proc/net/tcp /proc/net/tcp6 "
                    "&& "
                    f"grep -q ':{_DNS_PORT:04X} ' /proc/net/udp /proc/net/udp6 && "
                    if self.run_policy is not None
                    else ""
                )
                + "exit 0; i=$((i+1)); sleep 0.1; done; exit 1",
                timeout=15,
            )
        else:
            proxy_ip = None
        self._write_public_policy(
            "build-client.nft", _builder_rules(proxy_ip, run_port)
        )
        await self._container(command, image, self.owner)
        await command("exec", self.owner, "nft", "-f", "/policy/build-client.nft")
        await command("network", "disconnect", "none", self.owner)
        await command("network", "connect", self.network, self.owner)
        if self.proxy_url:
            client_ip = json.loads(
                await command(
                    "inspect",
                    "--format",
                    "{{json .NetworkSettings.Networks}}",
                    self.owner,
                )
            )[self.network]["IPAddress"]
            ipaddress.IPv4Address(client_ip)
            ports = (
                f"{{ {_PORT}, {run_port}, {_SNI_PORT} }}"
                if run_port != _PORT
                else str(_PORT)
            )
            dns = (
                f"\n  ip saddr {client_ip} udp dport {_DNS_PORT} accept"
                if run_port != _PORT
                else ""
            )
            self._write_public_policy(
                "build-proxy-input.nft",
                f"""table inet ge_build_proxy_input {{
 chain input {{
  type filter hook input priority filter; policy drop;
  ct state established,related accept
  iifname "lo" ip daddr 127.0.0.11 meta l4proto udp accept
  ip saddr {client_ip} tcp dport {ports} accept{dns}
 }}
}}
""",
            )
            await command(
                "exec", self.proxy, "nft", "-f", "/policy/build-proxy-input.nft"
            )

    async def _container(self, command: DockerCommand, image: str, name: str) -> None:
        await command(
            "run",
            "--detach",
            "--name",
            name,
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "NET_ADMIN",
            "--env",
            "GOMAXPROCS=2",
            "--env",
            "GOMEMLIMIT=96MiB",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "0.25",
            "--read-only",
            "--security-opt",
            "no-new-privileges",
            "--mount",
            f"type=bind,src={self.policy_root},dst=/policy,readonly",
            "--entrypoint",
            "/bin/sh",
            image,
            "-c",
            "exec sleep infinity",
        )

    def driver_options(self) -> list[str]:
        """`buildx create` options; split ports put RUN workers in their own netns."""
        args = ["--driver-opt", f"network=container:{self.owner}"]
        if self.run_policy is not None:
            args.extend(["--buildkitd-flags", "--oci-worker-net=bridge"])
        for name, value in self.proxy_environment().items():
            args.extend(["--driver-opt", f"env.{name}={value}"])
        return args

    def proxy_environment(self, url: str | None = None) -> dict[str, str]:
        """Proxy variables naming *url*, the daemon's proxy by default."""
        return {
            name: url or self.proxy_url or ""
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
        } | {"NO_PROXY": "", "no_proxy": "", "ALL_PROXY": "", "all_proxy": ""}

    def jvm_proxy_options(self, proxy: str | None = None) -> str | None:
        """`JAVA_TOOL_OPTIONS` naming *proxy* (the RUN steps' by default): the JVM
        ignores HTTP(S)_PROXY; Maven 3.9 reads these only with useSystemProperties."""
        url = urlsplit(proxy or self.run_proxy_url or self.proxy_url or "")
        if not (url.hostname and url.port):
            return None
        return " ".join(
            [
                *(
                    f"-D{scheme}.proxy{key}={value}"
                    for scheme in ("http", "https")
                    for key, value in (("Host", url.hostname), ("Port", url.port))
                ),
                "-Daether.connector.http.useSystemProperties=true",
            ]
        )

    def tool_proxy_variables(self, proxy: str | None = None) -> dict[str, str]:
        """Settings tools need behind *proxy* (RUN steps' by default): the JVM's, Node's
        and Yarn 2+'s proxy, and npm's update check off, as it hangs npm 10 there."""
        url = proxy or self.run_proxy_url or self.proxy_url or ""
        if (options := self.jvm_proxy_options(url)) is None:
            return {}
        return {
            "JAVA_TOOL_OPTIONS": options,
            "NODE_USE_ENV_PROXY": "1",
            "YARN_HTTP_PROXY": url,
            "YARN_HTTPS_PROXY": url,
            # npm 10's update check can hang `npm install` behind this proxy; it only
            # prints an upgrade notice, so no build or container needs it on.
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        }

    def container_environment(self) -> dict[str, str]:
        """Variables for a container behind the daemon's proxy, for every tool."""
        return self.proxy_environment() | self.tool_proxy_variables(self.proxy_url)

    def build_args(self) -> list[str]:
        """RUN steps' proxy variables, naming their own port when they have one."""
        return [
            part
            for name, value in self.proxy_environment(self.run_proxy_url).items()
            for part in ("--build-arg", f"{name}={value}")
        ]

    async def close(self, command: DockerCommand) -> None:
        errors = []
        for name in (self.owner, self.proxy):
            try:
                found = await command(
                    "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"
                )
                if found.strip():
                    await command("rm", "--force", name)
            except Exception as exc:
                errors.append(str(exc))
        try:
            if (
                await command(
                    "network", "ls", "--quiet", "--filter", f"name=^{self.network}$"
                )
            ).strip():
                await command("network", "rm", self.network)
        except Exception as exc:
            errors.append(str(exc))
        if errors:
            raise RuntimeError(
                "source build network cleanup failed: " + "; ".join(errors)
            )
