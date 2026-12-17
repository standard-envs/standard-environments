"""infra/temporal/provision.sh: what the Temporal VM's provisioning must keep true."""

from __future__ import annotations

import configparser
import json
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
  restart) [[ ! -f "$HOST/fail-restart" ]] || exit 7; up ;;
  start) up ;;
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
# Binaries and configuration applied with the proxy, server and UI.
TEMPORAL_STARTUP_FILES = [
    "opt/temporal/bin/cloud-sql-proxy",
    "opt/temporal/bin/temporal-server",
    "opt/temporal/bin/temporal",
    "opt/temporal/bin/temporal-sql-tool",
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
        for name in ("tailnet.nft", "tailnet-firewall.service"):
            self._put(f"src/{name}", "v1\n")
        self._put("active/tailnet-firewall", "")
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
        self.shell(script[script.index(start) : script.index(end)], changes)

    def shell(self, steps: str, changes: int = 0, expected: int = 0) -> str:
        """Run provisioning steps on the fake host and return their diagnostics."""
        script = PROVISION.read_text()
        helpers = script[
            script.index("changed() {") : script.index("install_from_tarball() {")
        ]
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
        assert done.returncode == expected, done.stderr
        return done.stderr

    def firewall(self, expected: int = 0) -> None:
        """Place and activate the firewall files."""
        script = PROVISION.read_text()
        self.shell(
            script[
                script.index("# Before the join") : script.index("wait_for_port() {")
            ],
            expected=expected,
        )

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
    """A run killed after placing a file counted it once; the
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


@pytest.mark.parametrize(
    "target",
    ["etc/temporal/tailnet.nft", "etc/systemd/system/tailnet-firewall.service"],
)
def test_firewall_retries_a_file_already_placed_before_interruption(
    host: Host, target: str
) -> None:
    """An active oneshot can still be running the previous rules or unit."""
    host.firewall()
    before = len(host.calls)
    host.change(f"src/{Path(target).name}")
    host.change(target)
    host.firewall()
    host.firewall()
    assert host.restarts(before) == ["restart tailnet-firewall"]


def test_firewall_restarts_on_first_use_inactivity_and_failed_unit_update(
    host: Host,
) -> None:
    """An unsuccessful restart must leave the previous activation recorded."""
    host.firewall()
    assert host.restarts(0) == ["restart tailnet-firewall"]
    (host.root / "active/tailnet-firewall").unlink()
    host.firewall()
    assert (host.root / "active/tailnet-firewall").exists()
    host.change("src/tailnet-firewall.service")
    failure = host.root / "fail-restart"
    failure.touch()
    host.firewall(expected=7)
    failure.unlink()
    before = len(host.calls)
    host.firewall()
    assert host.restarts(before) == ["restart tailnet-firewall"]


def test_every_installed_file_belongs_to_an_activation_group(host: Host) -> None:
    """Compare installed destinations with the groups the script applies."""
    script = PROVISION.read_text()
    files = script[
        script.index("install_from_tarball temporal_server") : script.index(
            "wait_for_port() {"
        )
    ]
    activate = script[
        script.index("systemctl enable --now cloud-sql-proxy") : script.index("cli() {")
    ]
    join = script[
        script.index('if key="$(gcloud secrets') : script.index("if (( changes == 0 ))")
    ]
    host.shell(
        r"""
here="$SOURCE"
INSTANCE_CONNECTION_NAME=instance
TLS_SECRET_PREFIX=test
fetch() { echo archive; }
install_from_tarball() { place archive "$bin/$2" 0755; }
nft() { :; }
place() { echo "$2" >> "$HOST/placed"; }
install() { if [[ $1 != -d ]]; then echo "${!#}" >> "$HOST/placed"; fi; }
applied() { start_files "$1" >> "$HOST/grouped"; }
""".replace("$SOURCE", str(PROVISION.parent))
        + files
        + activate
        + join
    )
    assert sorted((host.root / "placed").read_text().splitlines()) == sorted(
        (host.root / "grouped").read_text().splitlines()
    )


MISSING_TABLE = (
    'error reading current schema version:pq: relation "schema_version" does not exist'
)


def _schema(
    host: Host, database: str, error: str, expected: int, fail: str = ""
) -> str:
    """Fail the first update for one database and optionally fail setup or retry."""
    fields = {"error": error, "logging-call-at": "tools/sql/handler.go:53"}
    host._put(
        "error",
        "2026-12-17T13:52:06.733Z\t\033[31mERROR\033[0m\t"
        f"Unable to update SQL schema.\t{json.dumps(fields)}\n",
    )
    host._put(
        "opt/temporal/bin/temporal-sql-tool",
        f"""#!/bin/sh
shift 9
echo "$*" >> "$HOST/calls"
[ "$1" = "{database}" ] || exit 0
if [ ! -f "$HOST/attempted" ]; then
  touch "$HOST/attempted"
  cat "$HOST/error" >&2
  exit 1
fi
if [ "$2" = "{fail}" ]; then echo "ERROR $2 failed" >&2; exit 1; fi
""",
    )
    script = PROVISION.read_text()
    return host.shell(
        script[
            script.index("sql() {") : script.index("systemctl enable temporal-server")
        ],
        expected=expected,
    )


@pytest.mark.parametrize(
    "error",
    [
        "error reading current schema version:sql: no rows in result set",
        "error reading current schema version:no usable database connection found",
        "error reading current schema version:pq: permission denied "
        "for table schema_version",
        "error executing statement: " + MISSING_TABLE,
        MISSING_TABLE + " (other operation)",
    ],
)
def test_failed_update_preserves_the_error_without_setup(
    host: Host, error: str
) -> None:
    """A failed read or migration must not reset an initialized version to zero."""
    diagnostic = _schema(host, "temporal_visibility", error, 5)
    assert (host.root / "error").read_text() in diagnostic
    assert host.calls == [
        "temporal update-schema --schema-name postgresql/v12/temporal",
        "temporal_visibility update-schema --schema-name postgresql/v12/visibility",
    ]


@pytest.mark.parametrize(
    "database,schema", [("temporal", "temporal"), ("temporal_visibility", "visibility")]
)
def test_missing_version_table_runs_setup_then_retries_once(
    host: Host, database: str, schema: str
) -> None:
    """Bootstrap the database whose version table is absent."""
    _schema(host, database, MISSING_TABLE, 0)
    update = f"{database} update-schema --schema-name postgresql/v12/{schema}"
    assert [c for c in host.calls if c.split()[0] == database] == [
        update,
        f"{database} setup-schema -v 0.0",
        update,
    ]


@pytest.mark.parametrize("fail", ["setup-schema", "update-schema"])
def test_bootstrap_failure_reports_the_failing_step(host: Host, fail: str) -> None:
    """A failed setup or subsequent upgrade stops provisioning."""
    assert f"ERROR {fail} failed" in _schema(host, "temporal", MISSING_TABLE, 5, fail)
    assert host.calls[-1].startswith(f"temporal {fail} ")
