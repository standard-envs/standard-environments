"""infra/temporal/provision.sh: what the Temporal VM's provisioning must keep true."""

from __future__ import annotations

import configparser
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

PROVISION = Path(__file__).resolve().parents[3] / "infra" / "temporal" / "provision.sh"


def test_tailscale_never_takes_over_the_vms_dns() -> None:
    """On 2026-10-03 a live migration wedged tailscaled, whose MagicDNS was the VM's
    only resolver, so the Cloud SQL proxy could not resolve sqladmin.googleapis.com."""
    script = PROVISION.read_text()

    joined = "--hostname ge-temporal --accept-dns=false"
    assert f'"${{bin}}/tailscale" up --authkey "${{key}}" {joined}' in script
    # An already-joined VM is corrected too, since `up` runs only on first join.
    assert '"${bin}/tailscale" set --accept-dns=false' in script


def _service(name: str) -> configparser.SectionProxy:
    """Read the actual systemd service security and identity configuration."""
    configuration = configparser.ConfigParser(interpolation=None)
    configuration.read(PROVISION.parent / f"{name}.service")
    return configuration["Service"]


def test_proxy_uid_is_created_before_installing_the_dedicated_service(tmp_path) -> None:
    """The proxy runs with its provisioned UID instead of the metadata-blocked UID."""
    script = PROVISION.read_text()
    creation = script.split("id temporal", 1)[1].split("install -d", 1)[0]
    commands = tmp_path / "bin"
    commands.mkdir()
    calls = tmp_path / "users"
    for name, body in {
        "id": "exit 1\n",
        "useradd": f'echo "$*" >> "{calls}"\n',
    }.items():
        executable = commands / name
        executable.write_text("#!/bin/sh\n" + body)
        executable.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\nchanged() { :; }\nid temporal" + creation],
        env={**os.environ, "PATH": str(commands) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    proxy_uid = _service("cloud-sql-proxy")["User"]
    assert _service("temporal-server")["User"] == "temporal"
    assert _service("temporal-ui")["User"] == "temporal"
    assert proxy_uid != _service("temporal-server")["User"]
    assert proxy_uid != _service("temporal-ui")["User"]
    assert calls.read_text().splitlines() == [
        "--system --home /var/lib/temporal --shell /usr/sbin/nologin temporal",
        f"--system --home /var/lib/{proxy_uid} --shell /usr/sbin/nologin {proxy_uid}",
    ]
    assert script.index(f"id {proxy_uid}") < script.index(
        'place "${here}/${unit}.service"'
    )


@pytest.mark.parametrize("name", ["cloud-sql-proxy", "temporal-server", "temporal-ui"])
def test_metadata_isolation_services_cannot_gain_another_uid(name: str) -> None:
    """Privileged executables cannot escape the service socket UID rules."""
    assert _service(name).getboolean("NoNewPrivileges")


@pytest.mark.parametrize("name", ["temporal-server", "temporal-ui"])
def test_temporal_requires_the_metadata_firewall_before_starting(name: str) -> None:
    """A boot or failed firewall must not start an unguarded Temporal process."""
    configuration = configparser.ConfigParser(interpolation=None)
    configuration.read(PROVISION.parent / f"{name}.service")
    for dependency in ("Requires", "After"):
        assert "tailnet-firewall.service" in configuration["Unit"][dependency].split()
    script = PROVISION.read_text()
    assert script.index("systemctl restart tailnet-firewall") < script.index(
        "systemctl enable --now cloud-sql-proxy"
    )


def test_temporal_holds_little_in_memory() -> None:
    """2026-10-07: 1.31.2's default caches (128,000 workflows for an hour, 512 KB of
    events per shard) and an unbounded Go heap filled the 2 GB VM until it starved."""
    config = yaml.safe_load((PROVISION.parent / "config.yaml").read_text())
    client = config["dynamicConfigClient"]
    assert client["filepath"] == "/etc/temporal/config/dynamicconfig.yaml"
    script = PROVISION.read_text()
    assert (
        'place "${here}/dynamicconfig.yaml" /etc/temporal/config/dynamicconfig.yaml'
        in script
    )

    limits = yaml.safe_load((PROVISION.parent / "dynamicconfig.yaml").read_text())
    value = {key: rows[0]["value"] for key, rows in limits.items()}
    assert value["history.hostLevelCacheMaxSize"] == 4096
    assert value["history.cacheTTL"] == "5m"
    assert value["history.cacheBackgroundEvict"]["Enabled"] is True
    assert value["history.enableHostLevelEventsCache"] is True
    assert value["history.eventsHostLevelCacheMaxSizeBytes"] <= 32 * 1024 * 1024
    assert value["history.eventsCacheTTL"] == "5m"
    assert _service("temporal-server")["Environment"] == "GOMEMLIMIT=5GiB"


def test_the_heap_target_is_sized_for_the_temporal_vm() -> None:
    """2026-10-29: 652 running workflows outran a 512-entry cache on a 2 GB e2-small;
    the 5 GiB heap target and 4096-entry cache assume the 8 GB e2-standard-2."""
    module_dir = PROVISION.parents[2] / "infra/control-plane/modules/temporal-server"
    text = (module_dir / "variables.tf").read_text()
    assert re.search(
        r'variable "machine_type" \{[^}]*default\s*=\s*"e2-standard-2"', text
    )
