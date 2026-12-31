"""infra/main-vm/compose.yaml: what each container on the main VM is given."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "infra" / "main-vm" / "compose.yaml"


#: Every container that runs the app's code against the database.
CONTROL_PLANE_SERVICES = (
    "api",
    "worker",
    "score-worker",
    "finish-worker",
)


def _services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def _provisioned_namespace() -> str:
    """The namespace provision.sh creates on the hosted server."""
    text = (ROOT / "infra" / "temporal" / "provision.sh").read_text()
    match = re.search(r'^NAMESPACE="\$\{NAMESPACE:-([^}]+)\}"', text, re.MULTILINE)
    assert match, "provision.sh no longer names a default namespace"
    return match.group(1)


def test_temporal_clients_use_the_provisioned_namespace_and_their_own_pair() -> None:
    """Each Temporal client uses the provisioned namespace and its own pair."""
    services = _services()
    for name, pair in (
        ("api", "main-api"),
        ("worker", "main-worker"),
        ("score-worker", "main-worker"),
        ("finish-worker", "main-worker"),
    ):
        environment = services[name]["environment"]
        assert environment["GE_TEMPORAL__NAMESPACE"] == _provisioned_namespace()
        assert environment["GE_TEMPORAL__TLS_SERVER_NAME"] == "ge-temporal"
        assert (
            f"/etc/ge/temporal/{pair}:/etc/ge/temporal:ro" in services[name]["volumes"]
        )


def test_only_the_api_receives_checkout_and_claim_signing_secrets() -> None:
    """Mask both Stripe secrets and the refinement claim's key in the other services."""
    services = _services()
    shared = services["api"]["env_file"]
    assert shared == "/etc/ge/control-plane.env"
    for secret in (
        "GE_API_STRIPE_SECRET_KEY",
        "GE_API_STRIPE_WEBHOOK_SECRET",
        "GE_API_REFINEMENT_CLAIM_PRIVATE_KEY",
    ):
        assert secret not in services["api"]["environment"]
        for name, service in services.items():
            if name != "api" and service.get("env_file") == shared:
                assert service.get("environment", {}).get(secret) == "", (name, secret)


def test_only_the_main_worker_receives_the_meter_and_email_keys() -> None:
    """Mask the worker's Stripe meter and Resend keys in other shared-env services."""
    services = _services()
    worker = services["worker"]
    assert worker["env_file"] == "/etc/ge/control-plane.env"
    for secret in ("GE_WORKER_STRIPE_METER_SECRET_KEY", "GE_WORKER_RESEND_API_KEY"):
        assert secret not in worker["environment"]
        for name, service in services.items():
            if name != "worker" and service.get("env_file") == worker["env_file"]:
                assert service.get("environment", {}).get(secret) == "", (name, secret)


def test_the_vm_runs_no_temporal_server_orchestrator_or_caddy() -> None:
    """Only the app's own containers run; Cloud SQL is opened in-process (#583)."""
    assert set(_services()) == {
        "api",
        "worker",
        "score-worker",
        "finish-worker",
        "web",
    }


def test_every_container_logs_to_cloud_logging_by_service() -> None:
    for name, service in _services().items():
        assert service["logging"] == {
            "driver": "gcplogs",
            "options": {"labels": "com.docker.compose.service"},
        }, name


# Debian stable's own packages, unpinned like nftables on the Temporal server.
DEBIAN_PACKAGES = {"jq", "nftables"}


def test_startup_installs_docker_packages_at_pinned_versions() -> None:
    """PR 525 review: Docker's apt repo floats, so a fresh VM pins each package."""
    text = (ROOT / "infra" / "main-vm" / "startup.sh").read_text().replace("\\\n", " ")
    install = re.search(r"apt-get install -y --no-install-recommends (.+)", text)
    assert install, "startup.sh no longer installs Docker with apt"
    packages = dict(
        word.partition("=")[::2]
        for word in install.group(1).split()
        if word not in DEBIAN_PACKAGES
    )
    assert set(packages) == {
        "docker-ce",
        "docker-ce-cli",
        "containerd.io",
        "docker-compose-plugin",
    }
    assert all(version.endswith("~debian.12~bookworm") for version in packages.values())


def _startup_heredoc(path: str) -> str:
    text = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    match = re.search(
        rf"cat >{re.escape(path)} <<'(\w+)'\n(.*?)\n\1\n", text, re.DOTALL
    )
    assert match, f"startup.sh no longer writes {path}"
    return match.group(2)


def _run_docker_key_fragment(
    tmp_path: Path, keyring: Path, *, served: bytes, expected: bytes
) -> subprocess.CompletedProcess[str]:
    """Run startup.sh's install_docker_key with a curl stub serving *served*."""
    text = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    match = re.search(
        r"^install_docker_key\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL
    )
    assert match, "startup.sh no longer defines install_docker_key"
    payload = tmp_path / "served-key"
    payload.write_bytes(served)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-o" ]; then\n'
        "    shift\n"
        f'    cp {shlex.quote(str(payload))} "$1"\n'
        "    exit 0\n"
        "  fi\n"
        "  shift\n"
        "done\n"
        "exit 1\n"
    )
    curl.chmod(0o755)
    if sys.platform == "darwin":
        # macOS's sha256sum has no --check; shasum is the GNU-compatible checker.
        shim = bin_dir / "sha256sum"
        shim.write_text('#!/bin/sh\nexec shasum -a 256 "$@"\n')
        shim.chmod(0o755)
    script = (
        "set -euo pipefail\n"
        f"DOCKER_KEYRING_DIR={shlex.quote(str(keyring))}\n"
        f"DOCKER_GPG_SHA256={hashlib.sha256(expected).hexdigest()}\n"
        f"{match.group(0)}"
        "install_docker_key\n"
    )
    return subprocess.run(
        ["bash", "-c", script],
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}"),
        capture_output=True,
        text=True,
    )


def test_startup_refuses_a_docker_key_with_the_wrong_bytes(tmp_path: Path) -> None:
    """The key must verify before apt trusts it: wrong bytes never install."""
    keyring = tmp_path / "keyrings"
    keyring.mkdir()
    result = _run_docker_key_fragment(
        tmp_path, keyring, served=b"tampered", expected=b"release key"
    )
    assert result.returncode != 0
    assert not (keyring / "docker.asc").exists()
    assert not (keyring / "docker.asc.download").exists()


def test_startup_installs_a_docker_key_whose_bytes_match(tmp_path: Path) -> None:
    """A matching checksum installs the downloaded key and removes the temp copy."""
    keyring = tmp_path / "keyrings"
    keyring.mkdir()
    result = _run_docker_key_fragment(
        tmp_path, keyring, served=b"release key", expected=b"release key"
    )
    assert result.returncode == 0, result.stderr
    assert (keyring / "docker.asc").read_bytes() == b"release key"
    assert not (keyring / "docker.asc.download").exists()


DOCKER_RELEASE_KEY = Path(__file__).resolve().parent / "data" / "docker-release-key.asc"


def test_startup_pin_matches_the_docker_release_key() -> None:
    """The constant is the SHA-256 of the committed Docker release key."""
    digest = hashlib.sha256(DOCKER_RELEASE_KEY.read_bytes()).hexdigest()
    text = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    assert digest == "1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570"
    assert f"readonly DOCKER_GPG_SHA256={digest}" in text
    assert "2026-11-30" in text


@pytest.mark.skipif(shutil.which("gpg") is None, reason="requires gpg")
def test_the_docker_release_key_has_the_pinned_fingerprint() -> None:
    """The committed key's primary fingerprint matches the comment."""
    result = subprocess.run(
        ["gpg", "--show-keys", "--with-colons", str(DOCKER_RELEASE_KEY)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "fpr:::::::::9DC858229FC7DD38854AE2D88D81803C0EBFCD88:" in result.stdout


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0 or shutil.which("nft") is None,
    reason="requires Linux root and nft",
)
def test_the_web_egress_ruleset_is_valid_nft_syntax() -> None:
    """The ruleset parses before the boot script replaces the running table."""
    result = subprocess.run(
        ["nft", "--check", "-f", "-"],
        input=_startup_heredoc("/etc/ge/web-egress.nft"),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_the_public_web_container_cannot_fetch_the_vm_token() -> None:
    """PR 525 review: web shares the host network, so without this any code running
    in it could take the runtime account's token from metadata and read the vault."""
    web = _services()["web"]
    uid = web["user"].split(":")[0]
    assert web["cap_drop"] == ["ALL"]
    assert web["security_opt"] == ["no-new-privileges:true"]

    ruleset = _startup_heredoc("/etc/ge/web-egress.nft")
    for family, address in (
        ("ip", "169.254.169.254"),
        ("ip6", "fd20:ce::254"),
    ):
        assert (
            f"meta skuid {uid} {family} daddr {address} "
            "tcp dport != 53 reject with tcp reset" in ruleset
        )
    unit = _startup_heredoc("/etc/systemd/system/ge-web-egress.service")
    assert "Before=docker.service" in unit
    assert "ExecStart=/usr/sbin/nft -f /etc/ge/web-egress.nft" in unit


def _boot_files(
    tmp_path: Path, *, fault: str = "", pair: str = "valid"
) -> subprocess.CompletedProcess[str]:
    """Run the egress, credentials and release setup against local boot inputs."""
    text = (ROOT / "infra/main-vm/startup.sh").read_text()
    parts = [
        text[: text.index("if ! command -v docker")],
        text[text.index("# web (uid") : text.index("# Cloudflare's own")],
        text[text.index("# One client pair") : text.index("# The tunnel's ingress")],
        text[text.index("# What a release trusts") :],
    ]
    for name in ("run", "etc/systemd/system", "usr/local/bin", "opt/ge"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    (tmp_path / "etc/ge").mkdir(exist_ok=True)
    (tmp_path / "etc/ge/release.conf").write_text("GE_RELEASE_BUCKET=old\n")
    (tmp_path / "run/ge-startup-ready").touch()
    for client in ("main-api", "main-worker"):
        directory = tmp_path / "etc/ge/temporal" / client
        directory.mkdir(parents=True)
        for name in ("ca.pem", "client.pem", "client-key.pem"):
            (directory / name).write_text("original")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-subj",
            "/CN=test",
            "-keyout",
            "key",
            "-out",
            "cert",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    if pair == "unrelated":
        subprocess.run(
            [
                "openssl",
                "genpkey",
                "-algorithm",
                "EC",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-out",
                "key",
            ],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    elif pair == "missing":
        (tmp_path / "key").write_text("")
    elif pair == "malformed":
        key = tmp_path / "key"
        lines = key.read_text().splitlines()
        key.write_text(f"{lines[0]}\ninvalid\n{lines[-1]}\n")
    stubs = """
tunnel=0
install() { mkdir -p "${!#}"; }
chown() { :; }
systemctl() { [[ "$*" != "restart ge-web-egress" || "$FAULT" != nft ]]; }
curl() {
  local write_code=0 key="${!#}"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -w) write_code=1; shift 2 ;;
      *) key="$1"; shift ;;
    esac
  done
  key="${key##*/}"
  if ((write_code)); then
    if [[ "$key" == "$FAULT" ]]; then
      printf '\n500'
      return 0
    fi
    if [[ "$key" == ge-sandbox-* ]]; then
      if [[ "$key" == ge-sandbox-project && "$FAULT" == "sandbox-set" ]]; then
        printf 'sandboxes-test\n200'
        return 0
      fi
      if [[ "$key" == ge-sandbox-gateway-domain && "$FAULT" == "sandbox-set" ]]; then
        printf '\n200'
        return 0
      fi
      if [[ "$key" == ge-sandbox-*-subscription && "$FAULT" == "sandbox-set" ]]; then
        printf '%s\n200' "$key"
        return 0
      fi
      printf '\n404'
      return 0
    fi
    printf '%s\n200' "$key"
    return 0
  fi
  [[ "$key" != "$FAULT" && "$key" != ge-plugin-run-* ]] || return 1
  [[ "$FAULT" != "empty-$key" ]] || return 0
  printf '%s' "$key"
}
gcloud() {
  case "${!#}" in
    *-ca-cert) cat cert ;;
    *-client-*) cat cert key ;;
  esac
}
"""
    script = "\n".join(parts)
    for prefix in ("/etc/", "/run/", "/opt/", "/usr/local/"):
        script = script.replace(prefix, f"{tmp_path}{prefix}")
    return subprocess.run(
        ["bash", "-c", stubs + script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        env={**os.environ, "FAULT": fault},
    )


@pytest.mark.parametrize("fault", ["nft", ""])
def test_web_restart_requires_successful_boot(tmp_path: Path, fault: str) -> None:
    """Web can restart after a good boot and lacks its config if nft fails."""
    done = _boot_files(tmp_path, fault=fault)
    assert done.returncode == (1 if fault else 0), done.stderr
    compose = yaml.safe_load(COMPOSE.read_text())
    services = compose["services"]
    web = services["web"]
    assert web["restart"] == "unless-stopped"
    assert web.get("configs"), "web can restart before egress is installed"
    (marker,) = web["configs"]
    source = compose["configs"][marker["source"]]["file"]
    assert source == "/run/ge-startup-ready"
    assert (tmp_path / source.removeprefix("/")).is_file() == (not fault)
    for name in CONTROL_PLANE_SERVICES:
        assert marker not in services[name].get("configs", [])
    if not fault:
        conf = (tmp_path / "etc/ge/release.conf").read_text().splitlines()
        assert "GE_RELEASE_BUCKET=ge-release-bucket" in conf
        assert "GE_PLUGIN_RUN_JOB=" in conf
        assert "GE_SEARCH_V2_BUILD_PROJECT=project-id" in conf
        assert "GE_SEARCH_V2_BUILD_JOB=ge-search-v2-build-job" in conf
        assert "GE_SEARCH_V2_BUILD_REGION=ge-search-v2-build-region" in conf
        assert not [line for line in conf if line.startswith("GE_SANDBOX_")]
        for client in ("main-api", "main-worker"):
            directory = tmp_path / "etc/ge/temporal" / client
            assert (directory / "client.pem").read_bytes() == (
                tmp_path / "cert"
            ).read_bytes()
            assert (directory / "client-key.pem").read_bytes() == (
                tmp_path / "key"
            ).read_bytes()


@pytest.mark.parametrize("pair", ["missing", "malformed", "unrelated"])
def test_invalid_temporal_pair_preserves_installed_credentials(
    tmp_path: Path, pair: str
) -> None:
    """A broken client secret must leave both installed halves intact."""
    done = _boot_files(tmp_path, pair=pair)
    for client in ("main-api", "main-worker"):
        directory = tmp_path / "etc/ge/temporal" / client
        for name in ("ca.pem", "client.pem", "client-key.pem"):
            assert (directory / name).read_text() == "original"
        assert not list(directory.glob("*.new"))
    assert done.returncode != 0
    assert not (tmp_path / "run/ge-startup-ready").exists()


@pytest.mark.parametrize(
    "fault",
    [
        "ge-release-bucket",
        "empty-ge-release-bucket",
        "ge-cloud-sql-instance",
        "ge-temporal-endpoint",
        "ge-registry-host",
        "project-id",
    ],
)
def test_required_metadata_failure_preserves_release_conf(
    tmp_path: Path, fault: str
) -> None:
    """A failed required read cannot activate a watcher with incomplete settings."""
    done = _boot_files(tmp_path, fault=fault)
    assert (tmp_path / "etc/ge/release.conf").read_text() == "GE_RELEASE_BUCKET=old\n"
    assert done.returncode != 0
    assert not (tmp_path / "run/ge-startup-ready").exists()


def test_only_web_runs_as_the_blocked_uid() -> None:
    web_uid = _services()["web"]["user"].split(":")[0]
    for name, service in _services().items():
        if name != "web":
            assert str(service.get("user", "65532")).split(":")[0] != web_uid, name


AWS_DIR = "/etc/ge/aws"


def test_no_service_mounts_or_names_an_aws_key() -> None:
    """The AWS Batch lane is retired: no AWS profile reaches a container or the VM."""
    for name, service in _services().items():
        environment = service.get("environment") or {}
        assert "AWS_SHARED_CREDENTIALS_FILE" not in environment, name
        assert not any(AWS_DIR in volume for volume in service.get("volumes", [])), name
    text = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    assert AWS_DIR not in text
    assert "ge-main-awsbatch-credentials" not in text


def test_every_database_client_opens_cloud_sql_in_process() -> None:
    """No proxy socket: each client gets the release's instance and logs in itself."""
    services = _services()
    for name in CONTROL_PLANE_SERVICES:
        service = services[name]
        assert service["environment"]["GE_API_CLOUD_SQL_INSTANCE"] == (
            "${GE_CLOUD_SQL_INSTANCE:?set in deploy.env}"
        )
        assert not any("cloudsql" in volume for volume in service.get("volumes", []))
        assert "cloud-sql-proxy" not in service.get("depends_on", [])


def test_neither_the_image_nor_startup_carries_the_proxy() -> None:
    """The proxy binary and its socket directory went with the sidecar."""
    dockerfile = (ROOT / "images" / "control-plane" / "Dockerfile").read_text()
    startup = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    assert "cloud-sql-proxy" not in dockerfile.lower()
    assert "/run/ge-cloudsql" not in startup


def test_publication_trust_mount_is_public_only_and_read_only() -> None:
    """Runtime verification trust cannot be replaced through container writes."""
    public = "/etc/ge/runner-publications/runner-publication-public.pem"
    for name in ("api", "worker"):
        service = _services()[name]
        assert (
            service["environment"]["GE_RUNNER_PUBLICATION__PUBLIC_KEY_FILE"] == public
        )
        assert {
            "type": "bind",
            "source": str(Path(public).parent),
            "target": str(Path(public).parent),
            "read_only": True,
            "bind": {"create_host_path": False},
        } in service["volumes"]
        assert "GE_RUNNER_PUBLICATION__SIGNING_KEY_FILE" not in service["environment"]
        assert all(
            "runner-publication-private.pem" not in str(volume)
            for volume in service["volumes"]
        )


def test_every_control_plane_container_reaches_the_error_alert() -> None:
    """A container left out of the alert's filter fails without paging anyone."""
    alerting = (ROOT / "infra" / "control-plane" / "dev" / "alerting.tf").read_text()
    for name in set(_services()) - {"web"}:
        assert f'\\"{name}\\"' in alerting, name


def test_the_failed_jobs_page_names_every_task_secret_cause() -> None:
    """task_secret_missing stays off the page only while the filter uses the list.
    The runbook names each cause."""
    alerting = (ROOT / "infra" / "control-plane" / "dev" / "alerting.tf").read_text()
    runbook = (ROOT / "okf" / "runbooks" / "main-vm.md").read_text()
    failed = runbook.split("**GE failed jobs**:", 1)[1].split("\n- **", 1)[0]
    jobs = alerting.split(
        'resource "google_monitoring_alert_policy" "job_failures"', 1
    )[1].split("\nresource ", 1)[0]
    assert "local.user_caused_failure_reasons" in jobs
    assert '"task_secret_missing"' in alerting
    assert "no token saved" in failed
    assert "none the default" in failed
    assert "selected token that cannot be used" in failed
    assert "only four user-caused reasons" not in failed


def test_the_score_worker_serves_one_queue_and_holds_no_signing_key() -> None:
    """Rescoring has its own process, with nothing the job worker signs with."""
    service = _services()["score-worker"]
    assert service["environment"]["GE_WORKER_SERVES"] == '["scores"]'
    assert all("runner-admission" not in str(volume) for volume in service["volumes"])


def test_the_finish_worker_serves_one_queue_and_holds_no_signing_key() -> None:
    """Finishing has its own process, with nothing the job worker signs with."""
    service = _services()["finish-worker"]
    assert service["environment"]["GE_WORKER_SERVES"] == '["finish"]'
    assert all("runner-admission" not in str(volume) for volume in service["volumes"])


def test_build_admission_private_key_is_worker_only_and_read_only() -> None:
    """Only worker mounts the private directory; VM cloud credentials are shared."""
    services = _services()
    private = "/etc/ge/runner-admission/runner-admission-private.pem"
    assert (
        services["worker"]["environment"][
            "GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE"
        ]
        == private
    )
    assert {
        "type": "bind",
        "source": str(Path(private).parent),
        "target": str(Path(private).parent),
        "read_only": True,
        "bind": {"create_host_path": False},
    } in services["worker"]["volumes"]
    assert (
        "GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE"
        not in services["api"]["environment"]
    )
    assert all(
        "runner-admission" not in str(volume) for volume in services["api"]["volumes"]
    )
    for service in services.values():
        assert "GE_RUNNER_PUBLICATION__ADMISSION_PUBLIC_KEY_FILE" not in service.get(
            "environment", {}
        )


#: The declared scratch folder: every data-dir path the control plane reaches is here.
SCRATCH = "/run/ge"


def _volume_source(volume: str | dict[str, Any]) -> str:
    """The host side of a bind, in either compose spelling."""
    return volume["source"] if isinstance(volume, dict) else volume.split(":")[0]


def _image_user() -> str:
    """The uid the control-plane image runs as, from its Dockerfile."""
    dockerfile = (ROOT / "images" / "control-plane" / "Dockerfile").read_text()
    return re.findall(r"^USER (\d+):\d+$", dockerfile, flags=re.MULTILINE)[-1]


def test_no_service_binds_a_host_data_path() -> None:
    """Every bind is configuration under /etc/ge; the data disk is bound nowhere."""
    sources = {
        name: [_volume_source(volume) for volume in service.get("volumes", [])]
        for name, service in _services().items()
    }

    assert all(
        source.startswith("/etc/ge/") for bound in sources.values() for source in bound
    ), sources


def test_each_control_plane_service_writes_only_capped_memory() -> None:
    """Each service gets one tmpfs at the scratch folder: capped, private to the
    image's user, and gone with the container."""
    for name in CONTROL_PLANE_SERVICES:
        (mount,) = _services()[name]["tmpfs"]
        target, _, raw = mount.partition(":")
        options = dict(option.partition("=")[::2] for option in raw.split(","))

        assert target == SCRATCH, name
        assert re.fullmatch(r"\d+[mg]", options["size"]), (name, options)
        # A reload keeps v1 and two Search v2 pairs alongside the staged archive.
        assert options["size"] == ("1280m" if name == "api" else "512m"), name
        assert options["mode"] == "0700", (name, options)
        assert options["uid"] == options["gid"] == _image_user(), (name, options)


def test_a_control_plane_container_can_write_nowhere_else() -> None:
    """The root filesystem is read-only, so a write outside the tmpfs fails, and
    `TMPDIR` sends library temp files to the tmpfs (a read-only root has no `/tmp`)."""
    for name in CONTROL_PLANE_SERVICES:
        service = _services()[name]
        assert service["read_only"] is True, name
        assert service["environment"]["TMPDIR"] == SCRATCH, name


def test_the_data_dir_is_the_scratch_folder() -> None:
    """Compose sets `GE_DATA_DIR` to the tmpfs it mounts, in one file, and the secret's
    template does not: a value there could name a folder no container has."""
    for name in CONTROL_PLANE_SERVICES:
        assert _services()[name]["environment"]["GE_DATA_DIR"] == SCRATCH, name
    template = (COMPOSE.parent / "env.example").read_text().splitlines()

    assert [line for line in template if line.startswith("GE_DATA_DIR=")] == []


def test_search_job_coordinates_reach_the_api_and_control_worker() -> None:
    """The two processes share optional coordinates and leave opt-in to the secret."""
    keys = {f"GE_SEARCH_V2_BUILD_{name}" for name in ("PROJECT", "REGION", "JOB")}
    for service, config in _services().items():
        env = config.get("environment", {})
        assert "GE_SEARCH_V2_BUILD_ENABLED" not in env
        assert keys.intersection(env) == (
            keys if service in ("api", "worker") else set()
        )
        assert all(env[key] is None for key in keys.intersection(env))


def test_the_worker_is_told_the_plugin_run_job_from_terraform() -> None:
    """The plugin-run project and account reach the worker from metadata through
    deploy.env, never from the hand-kept env secret."""
    worker = _services()["worker"]["environment"]
    assert worker["GE_WORKER_PLUGIN_RUN_PROJECT"] == "${GE_PLUGIN_RUN_PROJECT:-}"
    assert worker["GE_WORKER_PLUGIN_RUN_SERVICE_ACCOUNT"] == (
        "${GE_PLUGIN_RUN_SERVICE_ACCOUNT:-}"
    )
    assert worker["GE_WORKER_PLUGIN_RUN_JOB"] == "${GE_PLUGIN_RUN_JOB:-}"
    assert worker["GE_WORKER_PLUGIN_RUN_REGION"] == "${GE_PLUGIN_RUN_REGION:-}"
    startup = (ROOT / "infra" / "main-vm" / "startup.sh").read_text()
    assert '"GE_PLUGIN_RUN_PROJECT=${project}"' in startup
    account = "GE_PLUGIN_RUN_SERVICE_ACCOUNT=$(metadata ge-plugin-run-service-account)"
    assert account in startup
    assert "GE_PLUGIN_RUN_JOB=$(metadata ge-plugin-run-job)" in startup
    assert "GE_PLUGIN_RUN_REGION=$(metadata ge-plugin-run-region)" in startup
    example = (ROOT / "infra" / "main-vm" / "env.example").read_text()
    assert not re.search(r"^GE_WORKER_PLUGIN_RUN_", example, re.MULTILINE)


def test_the_worker_is_given_the_build_recovery_topic_terraform_creates() -> None:
    """The worker gets the topic runner_build_events.tf names, in the VM's own project,
    so no operator copies it into the env secret."""
    terraform = (ROOT / "infra" / "gcpbatch" / "runner_build_events.tf").read_text()
    topic = re.search(
        r'"google_pubsub_topic" "runner_build_recovery" \{[^}]*?\bname\s*=\s*"([^"]+)"',
        terraform,
    )
    assert topic, "runner_build_events.tf no longer names the recovery topic"
    project = "${GE_PLUGIN_RUN_PROJECT}"
    worker = _services()["worker"]["environment"]
    assert worker.get("GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC") == (
        f"${{GE_PLUGIN_RUN_PROJECT:+projects/{project}/topics/{topic[1]}}}"
    )


SANDBOX_ENV_KEYS = (
    "GE_SANDBOX_PROJECT",
    "GE_SANDBOX_SUBNETWORK",
    "GE_SANDBOX_LAUNCHER_ACCOUNT",
    "GE_SANDBOX_GATEWAY_ACCOUNT",
    "GE_SANDBOX_OUTPUTS_BUCKET",
    "GE_SANDBOX_VAULT_BUCKET",
    "GE_SANDBOX_SSH_CA_KEY",
    "GE_SANDBOX_ENVIRONMENT",
    "GE_SANDBOX_GATEWAY_DOMAIN",
    "GE_SANDBOX_GATEWAY_AUDIENCE",
    "GE_SANDBOX_GATEWAY_ADDRESS",
    "GE_SANDBOX_EVENTS_SUBSCRIPTION",
    "GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION",
)


def test_sandbox_settings_are_absent_when_unset_and_scoped_to_api_and_worker() -> None:
    """Sandbox keys carry no value so unset keys stay absent, on api/worker only."""
    services = _services()
    for name in ("api", "worker"):
        env = services[name]["environment"]
        assert {k: env[k] for k in SANDBOX_ENV_KEYS} == {
            k: None for k in SANDBOX_ENV_KEYS
        }, name
    for name in ("score-worker", "finish-worker", "web"):
        env = services[name].get("environment", {})
        assert not [k for k in env if k.startswith("GE_SANDBOX_")], name
    forms = (
        ("infra/main-vm/startup.sh", r'^  "{}:'),
        ("infra/main-vm/ge-release.sh", r"^\s+{}$"),
    )
    for rel, form in forms:
        text = (ROOT / rel).read_text()
        missing = [
            k for k in SANDBOX_ENV_KEYS if not re.search(form.format(k), text, re.M)
        ]
        assert not missing, rel
    example = (ROOT / "infra/main-vm/env.example").read_text()
    assert not re.search(r"^GE_SANDBOX_", example, re.MULTILINE)


def test_startup_writes_only_nonempty_sandbox_settings_to_release_conf(
    tmp_path: Path,
) -> None:
    """startup.sh omits HTTP 404 and empty sandbox metadata, writing real values."""
    done = _boot_files(tmp_path, fault="sandbox-set")
    assert done.returncode == 0, done.stderr
    conf = (tmp_path / "etc/ge/release.conf").read_text().splitlines()
    sandbox = [line for line in conf if line.startswith("GE_SANDBOX_")]
    assert sandbox == [
        "GE_SANDBOX_PROJECT=sandboxes-test",
        "GE_SANDBOX_EVENTS_SUBSCRIPTION=ge-sandbox-events-subscription",
        "GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION=ge-sandbox-build-logs-subscription",
    ]


@pytest.mark.parametrize(
    ("code", "body", "exit_code", "expected_rc", "expected_out"),
    [
        ("200", "val", 0, 0, "val"),
        ("404", "", 0, 0, ""),
        ("500", "err", 0, 1, ""),
        ("", "", 22, 1, ""),
    ],
)
def test_startup_metadata_optional_handles_200_404_and_errors(
    code: str, body: str, exit_code: int, expected_rc: int, expected_out: str
) -> None:
    """metadata_optional returns empty on 404 and fails on errors."""
    text = (ROOT / "infra/main-vm/startup.sh").read_text()
    fn = text[text.index("metadata_optional() {") : text.index("secret() {")]
    stub = f"""
curl() {{
  (( {exit_code} == 0 )) || return {exit_code}
  printf '%s\n%s' {body!r} {code!r}
}}
"""
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", stub + fn + "metadata_optional k"],
        text=True,
        capture_output=True,
    )
    assert done.returncode == expected_rc, done.stderr
    assert done.stdout == expected_out


def test_worker_settings_are_in_environment_files_mounted_by_worker() -> None:
    """Copying each template section must deliver worker settings to the worker."""
    mounted = _services()["worker"]["env_file"]
    section = None
    for line in (COMPOSE.parent / "env.example").read_text().splitlines():
        if match := re.match(r"# --- (\S+) ", line):
            section = match.group(1)
        if line.startswith("GE_WORKER_"):
            assert section in mounted, f"{line.split('=')[0]} is in {section}"


def test_the_temporal_workers_get_the_grace_they_ask_for() -> None:
    """Workers and api get their shutdown grace; web keeps Docker's default."""
    from ge_worker.settings import WorkerSettings

    # Review (a raised GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS outgrows 150 s, PR 1409): no
    # deploy config sets it (infra/, .github/, .env), so the default is what runs.
    asked = WorkerSettings.model_fields["activity_heartbeat_seconds"].default
    services = _services()
    workers = {
        name
        for name, service in services.items()
        if service.get("command") == ["python", "-m", "ge_worker.main"]
    }
    assert workers == {"worker", "score-worker", "finish-worker"}
    for name in workers:
        grace = re.fullmatch(r"(\d+)s", str(services[name].get("stop_grace_period")))
        assert grace and int(grace.group(1)) >= asked + 30, name
    assert services["api"]["stop_grace_period"] == "150s"
    assert "stop_grace_period" not in services["web"]
    for name in set(CONTROL_PLANE_SERVICES) - workers - {"api"}:
        assert "stop_grace_period" not in services[name], name


@pytest.mark.parametrize(
    ("has_serve", "runs"),
    [(True, "python -m ge_api.serve"), (False, "uvicorn ge_api.main:app")],
)
def test_the_api_serves_on_a_shared_port_or_falls_back_on_an_older_image(
    tmp_path: Path, has_serve: bool, runs: str
) -> None:
    """ge_api.serve shares the port; a rollback image without it runs plain uvicorn."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    probe = 0 if has_serve else 1
    (bin_dir / "python").write_text(
        f'#!/bin/sh\n[ "$1" = -c ] && exit {probe}\necho python "$@"\n'
    )
    (bin_dir / "uvicorn").write_text('#!/bin/sh\necho uvicorn "$@"\n')
    for tool in ("python", "uvicorn"):
        (bin_dir / tool).chmod(0o755)
    # Compose turns `$$` into `$` before the container runs the command.
    command = [part.replace("$$", "$") for part in _services()["api"]["command"]]

    done = subprocess.run(
        command,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout.strip() == f"{runs} --host=127.0.0.1 --port=8001"
