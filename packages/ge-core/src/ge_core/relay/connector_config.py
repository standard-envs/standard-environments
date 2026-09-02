"""Render the connector configuration a user downloads (ticket 144).

The connector is frp's ``frpc`` -- a pinned single binary the user fetches,
never our codebase. Everything it needs is in one ``frpc.toml`` we render:
where to dial, the per-endpoint token the relay plugin checks at login, and
the exact relay port we allocated. The plugin refuses any other port.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType

__all__ = ["ConnectorTarget", "render_frpc_toml", "run_commands"]

_HOST = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?)*$"
)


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
        if not re.fullmatch(r"[0-9.]+|localhost", self.local_ip):
            raise ValueError("local ip must be a literal address")

    def __repr__(self) -> str:
        return f"ConnectorTarget(server_addr={self.server_addr!r}, token=set)"


def render_frpc_toml(target: ConnectorTarget) -> str:
    """The complete ``frpc.toml`` (frp v0.6x TOML schema)."""
    return (
        f'serverAddr = "{target.server_addr}"\n'
        f"serverPort = {target.server_port}\n"
        f'user = "{target.user}"\n'
        "loginFailExit = true\n"
        "\n"
        "transport.tls.enable = true\n"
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


def run_commands(config_path: str = "frpc.toml") -> MappingProxyType[str, str]:
    """One-line run command per OS, given the saved config path."""
    return MappingProxyType(
        {
            "linux": f"./frpc -c {config_path}",
            "macos": f"./frpc -c {config_path}",
            "windows": f".\\frpc.exe -c {config_path}",
        }
    )
