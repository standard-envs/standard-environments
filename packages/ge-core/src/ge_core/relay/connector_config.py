"""Render the ``frpc.toml`` a user runs with the pinned frpc binary: relay
address, per-endpoint token, and the allocated port (ticket 144)."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from types import MappingProxyType

__all__ = [
    "CONNECTOR_CA_FILE_NAME",
    "RELAY_HOST_PATTERN",
    "ConnectorTarget",
    "render_frpc_toml",
    "run_commands",
    "run_notes",
]

#: One bare DNS name (or literal address), 253 chars over 63-char labels. The
#: single rule for ``relay.public_host``; ``ge_core.config`` imports it.
RELAY_HOST_PATTERN = (
    r"^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
    r"(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)

#: The relay CA the connector pins; the file sits beside ``frpc.toml``.
CONNECTOR_CA_FILE_NAME = "ge-relay-ca.pem"

_HOST = re.compile(RELAY_HOST_PATTERN)


@dataclass(frozen=True, repr=False)
class ConnectorTarget:
    server_addr: str
    server_port: int
    #: Per-endpoint login token; shown once, stored only as a secret ref.
    token: str
    #: Namespaces the proxy name on the relay; the endpoint's short id.
    user: str
    local_port: int
    remote_port: int
    local_ip: str = "127.0.0.1"

    def __post_init__(self) -> None:
        if not _HOST.fullmatch(self.server_addr.casefold()):
            raise ValueError("relay server address must be a bare hostname")
        for port in (self.server_port, self.local_port, self.remote_port):
            if not 0 < port <= 65535:
                raise ValueError("ports must be within 1-65535")
        if not self.token or not self.token.isascii() or '"' in self.token:
            raise ValueError("connector token must be nonempty plain ASCII")
        if not re.fullmatch(r"[a-z0-9]{4,32}", self.user):
            raise ValueError("connector user must be a short lowercase id")
        if self.local_ip != "localhost":
            try:
                ipaddress.ip_address(self.local_ip)
            except ValueError:
                raise ValueError("local ip must be a literal address") from None

    def __repr__(self) -> str:
        return f"ConnectorTarget(server_addr={self.server_addr!r}, token=set)"


def render_frpc_toml(target: ConnectorTarget) -> str:
    """The complete ``frpc.toml`` (frp 0.71.0 TOML schema). TLS pins the relay
    CA and its name: without both, frpc accepts any certificate (review B2)."""
    return (
        f'serverAddr = "{target.server_addr}"\n'
        f"serverPort = {target.server_port}\n"
        f'user = "{target.user}"\n'
        "loginFailExit = true\n"
        "\n"
        "transport.tls.enable = true\n"
        f'transport.tls.trustedCaFile = "{CONNECTOR_CA_FILE_NAME}"\n'
        f'transport.tls.serverName = "{target.server_addr}"\n'
        "\n"
        "[metadatas]\n"
        f'token = "{target.token}"\n'
        "\n"
        "[[proxies]]\n"
        'name = "models"\n'
        'type = "tcp"\n'
        f'localIP = "{target.local_ip}"\n'
        f"localPort = {target.local_port}\n"
        f"remotePort = {target.remote_port}\n"
    )


_CONFIG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def run_commands(config_path: str = "frpc.toml") -> MappingProxyType[str, str]:
    """One-line run command per OS; the path is a bare name, never shell text.
    ``run_notes`` carries the CA placement the rendered TOML depends on."""
    if not _CONFIG_NAME.fullmatch(config_path):
        raise ValueError("connector config path must be a bare file name")
    return MappingProxyType(
        {
            "linux": f"./frpc -c {config_path}",
            "macos": f"./frpc -c {config_path}",
            "windows": f".\\frpc.exe -c {config_path}",
        }
    )


def run_notes(config_path: str = "frpc.toml") -> MappingProxyType[str, str]:
    """The per-OS prerequisite for the matching ``run_commands`` entry: the
    rendered TOML names the CA by bare file name, so it is resolved from cwd."""
    if not _CONFIG_NAME.fullmatch(config_path):
        raise ValueError("connector config path must be a bare file name")
    unix = (
        f"Save {CONNECTOR_CA_FILE_NAME} next to {config_path} and run frpc from "
        f"that directory; {config_path} pins it as transport.tls.trustedCaFile."
    )
    windows = (
        f"Save {CONNECTOR_CA_FILE_NAME} in the same folder as {config_path} and "
        f"run frpc.exe there; {config_path} pins it as transport.tls.trustedCaFile."
    )
    return MappingProxyType({"linux": unix, "macos": unix, "windows": windows})
