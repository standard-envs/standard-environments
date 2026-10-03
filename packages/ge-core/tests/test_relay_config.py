"""infra/relay/frps.toml: the values it restates agree with where they are defined."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ge_core.config import RelaySettings

ROOT = Path(__file__).resolve().parents[3]


def _frps() -> dict[str, Any]:
    """The shipped frps configuration, parsed."""
    return tomllib.loads((ROOT / "infra" / "relay" / "frps.toml").read_text())


def _api_port() -> int:
    """The port the main VM's API container listens on."""
    compose = yaml.safe_load((ROOT / "infra" / "main-vm" / "compose.yaml").read_text())
    ports = [
        argument.removeprefix("--port=")
        for argument in compose["services"]["api"]["command"]
        if str(argument).startswith("--port=")
    ]
    assert len(ports) == 1, "the api command no longer names one --port"
    return int(ports[0])


def test_the_plugin_calls_the_port_the_api_listens_on() -> None:
    """The plugin address is loopback on the main VM API's port."""
    (plugin,) = _frps()["httpPlugins"]
    address = urlsplit(plugin["addr"])
    assert (address.hostname, address.port) == ("127.0.0.1", _api_port())


def test_the_public_bind_and_port_range_match_the_relay_settings() -> None:
    """`bindPort` and `allowPorts` equal the `RelaySettings` defaults."""
    frps, settings = _frps(), RelaySettings()
    first, last = (int(part) for part in settings.port_range.split("-"))
    assert frps["bindPort"] == settings.public_port
    assert frps["allowPorts"] == [{"start": first, "end": last}]
