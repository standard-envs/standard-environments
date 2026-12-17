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


def test_tailscaled_requires_and_follows_the_tailnet_firewall() -> None:
    """A failed tailnet firewall must stop tailscaled, not leave its listeners open."""
    configuration = configparser.ConfigParser(interpolation=None)
    configuration.read(PROVISION.parent / "tailscaled.service")
    for dependency in ("Requires", "After"):
        assert "tailnet-firewall.service" in configuration["Unit"][dependency].split()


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


FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >>"$HOST/calls"
verb="$1"; shift
units=(); now=0
for arg in "$@"; do
  case "$arg" in --now) now=1 ;; --*) ;; *) units+=("$arg") ;; esac
done
up() { for unit in "${units[@]}"; do touch "$HOST/active/$unit"; done; }
case "$verb" in
  is-active) [[ -e "$HOST/active/${units[0]}" ]] ;;
  start | restart) up ;;
  enable) if ((now)); then up; fi ;;
esac
"""
# Executables the run calls; the VM's own tools are replaced by these.
FAKE_TOOLS = {
    "fakes/systemctl": FAKE_SYSTEMCTL,
    "fakes/gcloud": "#!/bin/sh\necho tailnet-key\n",
    "opt/temporal/bin/temporal-sql-tool": "#!/bin/sh\n",
    "opt/temporal/bin/tailscale": '#!/bin/sh\necho "tailscale $*" >>"$HOST/calls"\n',
}
# What cloud-sql-proxy, temporal-server and temporal-ui read only when they start.
TEMPORAL_STARTUP_FILES = [
    "opt/temporal/bin/cloud-sql-proxy",
    "opt/temporal/bin/temporal-server",
    "opt/temporal/bin/ui-server",
    "etc/temporal/instance.env",
    "etc/temporal/config/production.yaml",
    "etc/temporal/config/dynamicconfig.yaml",
    "etc/temporal-ui/config/production.yaml",
    "etc/temporal/tls/ca.pem",
    "etc/temporal/tls/server.pem",
    "etc/temporal/tls/server-key.pem",
    "etc/systemd/system/cloud-sql-proxy.service",
    "etc/systemd/system/temporal-server.service",
    "etc/systemd/system/temporal-ui.service",
]
TAILSCALE_STARTUP_FILES = [
    "opt/temporal/bin/tailscale",
    "opt/temporal/bin/tailscaled",
    "src/tailscaled.service",
]


class Host:
    """The Temporal VM in a temp folder, with provision.sh's own text run on it."""

    def __init__(self, root: Path) -> None:
        """Lay out the files the services start from; every unit already runs."""
        self.root = root
        for name in TEMPORAL_STARTUP_FILES + TAILSCALE_STARTUP_FILES:
            self._put(name, "v1\n")
        for name, body in FAKE_TOOLS.items():
            self._put(name, body).chmod(0o755)
        for unit in ("cloud-sql-proxy", "temporal-server", "temporal-ui", "tailscaled"):
            self._put(f"active/{unit}", "")

    def _put(self, name: str, text: str) -> Path:
        """Write one file under the root, making its folder."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def change(self, name: str) -> None:
        """Append a line to a file, as a run placing it before being cut off would."""
        with (self.root / name).open("a") as file:
            file.write("# changed\n")

    @property
    def calls(self) -> list[str]:
        """Every systemctl and tailscale call so far, in order."""
        log = self.root / "calls"
        return log.read_text().splitlines() if log.exists() else []

    def restarts(self, since: int) -> list[str]:
        """The restart calls made after the first `since` calls."""
        return [c for c in self.calls[since:] if c.startswith("restart ")]

    def run(self, start: str, end: str, changes: int = 0) -> None:
        """Run the script's text from `start` to `end` as one provisioning run."""
        script = PROVISION.read_text()
        helpers = script[
            script.index("changed() {") : script.index("install_from_tarball() {")
        ]
        steps = script[script.index(start) : script.index(end)]
        root = self.root
        setup = (
            f"set -euo pipefail\nbin={root}/opt/temporal/bin\ncache={root}/cache\n"
            f"tls={root}/etc/temporal/tls\nhere={root}/src\nchanges={changes}\n"
            "DATABASE_USER=u\nTAILSCALE_SECRET=s\nwait_for_port() { :; }\n"
            f"mkdir -p {root}/cache\n"
        )
        text = setup + (helpers + steps).replace("/etc/", f"{root}/etc/")
        path = f"{root}/fakes:{os.environ['PATH']}"
        done = subprocess.run(
            ["bash", "-c", text],
            env={**os.environ, "HOST": str(root), "PATH": path},
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr

    def activate(self, changes: int = 0) -> None:
        """One run's proxy, schema, server and UI steps."""
        self.run("systemctl enable --now cloud-sql-proxy", "cli() {", changes)

    def join(self) -> None:
        """One run's tailnet step."""
        self.run('if key="$(gcloud secrets', "if (( changes == 0 ))")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    """A VM whose units all run."""
    return Host(tmp_path)


def test_the_first_run_restarts_once_and_a_clean_rerun_restarts_nothing(
    host: Host,
) -> None:
    """No hash is stored before the first run, so it restarts; the hash it stores
    lets the next run, with nothing changed, restart nothing."""
    host.activate()
    assert "restart cloud-sql-proxy" in host.calls
    assert "restart temporal-server temporal-ui" in host.calls
    first = len(host.calls)

    host.activate()

    assert host.restarts(first) == []


@pytest.mark.parametrize("name", TEMPORAL_STARTUP_FILES)
def test_a_rerun_restarts_what_a_cut_short_run_left_unapplied(
    host: Host, name: str
) -> None:
    """A run killed after placing a file the services read at start counted it once; the
    next run finds it unchanged (changes=0) and must still restart the services."""
    host.activate()
    before = len(host.calls)
    host.change(name)

    host.activate(changes=0)

    assert host.restarts(before) == [
        "restart cloud-sql-proxy",
        "restart temporal-server temporal-ui",
    ]


def test_a_stopped_ui_starts_alone_and_nothing_restarts(host: Host) -> None:
    """The UI does not Require the server, so a server restart never revives it; an
    unchanged run starts it without restarting the healthy server."""
    host.activate()
    before = len(host.calls)
    (host.root / "active/temporal-ui").unlink()

    host.activate()

    assert (host.root / "active/temporal-ui").exists()
    assert host.restarts(before) == []


@pytest.mark.parametrize("name", TAILSCALE_STARTUP_FILES)
def test_tailscaled_restarts_only_when_its_binary_or_unit_changed(
    host: Host, name: str
) -> None:
    """`enable --now` leaves a running daemon on its old binary and unit; the restart
    comes after the last tailscale call, so none of them races the new daemon."""
    host.join()
    before = len(host.calls)

    host.join()
    assert host.restarts(before) == []

    host.change(name)
    host.join()
    calls = host.calls
    assert "restart tailscaled" in calls[before:]
    last_cli = max(i for i, c in enumerate(calls) if c.startswith("tailscale "))
    assert calls.index("restart tailscaled", before) > last_cli
