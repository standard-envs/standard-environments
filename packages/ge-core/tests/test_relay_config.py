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


def test_the_install_commands_name_the_pinned_release() -> None:
    """The README's install block downloads the asset `frp-release.toml` pins, with its
    digest, into the relay's own folder; a bump there names the README line to fix."""
    release = tomllib.loads((ROOT / "infra" / "relay" / "frp-release.toml").read_text())
    asset = release["assets"]["linux_amd64"]
    url = release["url_template"].format(
        version=release["version"], asset=asset["asset"]
    )
    readme = (ROOT / "infra" / "relay" / "README.md").read_text()

    assert url in readme, f"infra/relay/README.md does not download {url}"
    assert f"{asset['sha256']}  /opt/ge-relay/frp.tar.gz" in readme, (
        "infra/relay/README.md does not check the pinned sha256"
    )
    # Root downloaded the archive, so root reads it: a 077 umask leaves it mode 0600.
    assert '/opt/ge-relay/frp.tar.gz" | sudo sha256sum -c' in readme
    member = f"{asset['asset'].removesuffix('.tar.gz')}/frps"
    extract = f"--no-same-owner --strip-components=1 {member}"
    assert extract in readme, f"infra/relay/README.md does not extract {member} as root"
