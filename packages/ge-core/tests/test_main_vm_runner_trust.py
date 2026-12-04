"""Boot installs real runner PEMs before replacing the VM's Compose definition."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[3]
STARTUP = ROOT / "infra/main-vm/startup.sh"


def _boot_trust(
    tmp_path: Path,
    missing: str = "",
    malformed: str = "",
    *,
    fail_private_move: bool = False,
    first_boot: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run boot installation with real PEMs and an isolated secret reader."""
    text = STARTUP.read_text()
    assert "install_runner_trust() {" in text
    function = text.split("install_runner_trust() {", 1)[1].split("\n}\n", 1)[0]
    function = "install_runner_trust() {" + function + "\n}\n"
    function = function.replace("/etc/ge/", f"{tmp_path}/ge/")
    function = function.replace("-o root -g root", "")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    public = (
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    private = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    for name, value in [
        ("ge-main-runner-publication-public", public),
        ("ge-main-runner-admission-private", private),
    ]:
        if name != missing:
            (secrets / name).write_bytes(b"not a PEM" if name == malformed else value)
    previous = tmp_path / "previous"
    previous.mkdir()
    (previous / "runner-publication-public.pem").write_bytes(
        Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    (previous / "runner-admission-private.pem").write_bytes(
        Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    for directory, name in [
        ("runner-publications", "runner-publication-public.pem"),
        ("runner-admission", "runner-admission-private.pem"),
    ]:
        path = tmp_path / "ge" / directory / name
        path.parent.mkdir(parents=True)
        if not first_boot:
            path.write_bytes((previous / name).read_bytes())
            path.chmod(0o444 if "public" in name else 0o600)
    fault = (
        f'mv() {{ if [[ $1 == "{tmp_path}/ge/runner-admission/'
        'runner-admission-private.pem.new" ]]; then return 1; fi; '
        'command mv "$@"; }\n'
        if fail_private_move
        else ""
    )
    script = (
        "set -euo pipefail\numask 077\n"
        f"RUNTIME_UID={os.getuid()}\n"
        f"secret() {{ cat '{secrets}/'$1; }}\n"
        f"chown() {{ printf '%s\\n' \"$*\" >>'{tmp_path}/ownership'; }}\n"
        + fault
        + function
        + f"install_runner_trust\ntouch '{tmp_path}/release-started'\n"
    )
    return subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "PATH": "/opt/homebrew/opt/openssl@3/bin:" + os.environ["PATH"],
        },
        capture_output=True,
        text=True,
    )


def test_boot_installs_both_runner_halves_with_runtime_ownership(
    tmp_path: Path,
) -> None:
    """The admission PEM stays private while publication trust is container-readable."""
    done = _boot_trust(tmp_path)
    assert done.returncode == 0, done.stderr
    public = tmp_path / "ge/runner-publications/runner-publication-public.pem"
    private = tmp_path / "ge/runner-admission/runner-admission-private.pem"
    assert (
        public.read_bytes()
        == (tmp_path / "secrets/ge-main-runner-publication-public").read_bytes()
    )
    assert (
        private.read_bytes()
        == (tmp_path / "secrets/ge-main-runner-admission-private").read_bytes()
    )
    assert public.stat().st_mode & 0o777 == 0o444
    assert private.stat().st_mode & 0o777 == 0o600
    assert private.parent.stat().st_mode & 0o777 == 0o700
    assert (
        f"{os.getuid()}:{os.getuid()} {private}.new"
        in (tmp_path / "ownership").read_text()
    )
    assert done.stdout == ""
    assert (tmp_path / "release-started").exists()


@pytest.mark.parametrize(
    "missing",
    ["ge-main-runner-publication-public", "ge-main-runner-admission-private"],
)
def test_a_missing_secret_preserves_existing_keys_and_blocks_release(
    tmp_path: Path, missing: str
) -> None:
    """A missing secret cannot replace either key or activate Compose."""
    done = _boot_trust(tmp_path, missing)
    assert done.returncode != 0
    assert not (tmp_path / "release-started").exists()
    for directory, name in [
        ("runner-publications", "runner-publication-public.pem"),
        ("runner-admission", "runner-admission-private.pem"),
    ]:
        path = tmp_path / "ge" / directory / name
        assert path.read_bytes() == (tmp_path / "previous" / path.name).read_bytes()
        assert not path.with_suffix(path.suffix + ".new").exists()


def test_boot_installs_trust_before_compose_and_release_activation() -> None:
    """Failing key fetch must precede publishing the pending Compose mounts."""
    text = STARTUP.read_text()
    assert (
        text.index("\ninstall_runner_trust\n")
        < text.index("metadata ge-compose >/opt/ge/compose.yaml.new")
        < text.index("systemctl restart --no-block ge-release")
    )


@pytest.mark.parametrize(
    "name", ["ge-main-runner-publication-public", "ge-main-runner-admission-private"]
)
def test_a_malformed_secret_preserves_both_existing_keys(
    tmp_path: Path, name: str
) -> None:
    """Parsing errors must stop boot without replacing either existing trust file."""
    done = _boot_trust(tmp_path, malformed=name)
    assert done.returncode != 0
    assert not (tmp_path / "release-started").exists()
    for path in (tmp_path / "ge").glob("*/*.pem"):
        assert path.read_bytes() == (tmp_path / "previous" / path.name).read_bytes()


@pytest.mark.parametrize("installed", [True, False])
def test_boot_quiesces_an_existing_release_watcher_before_provisioning(
    tmp_path: Path, installed: bool
) -> None:
    """A live watcher cannot race boot; a first boot has no unit to stop."""
    prelude = STARTUP.read_text().split("if ! command -v docker", 1)[0]
    prelude = prelude.replace("/run/ge-startup-ready", str(tmp_path / "startup-ready"))
    calls = tmp_path / "systemctl-calls"
    script = (
        "set -euo pipefail\n"
        f"systemctl() {{ printf '%s\\n' \"$*\" >>'{calls}'; "
        f"if [[ $1 == cat ]]; then return {0 if installed else 1}; fi; }}\n" + prelude
    )
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert calls.read_text().splitlines() == ["cat ge-release.service"] + (
        ["stop ge-release.service"] if installed else []
    )
    assert STARTUP.read_text().index("systemctl stop ge-release.service") < (
        STARTUP.read_text().index("\ninstall_runner_trust\n")
    )


def test_release_boot_waits_for_successful_metadata_provisioning() -> None:
    """Boot cannot start a release before provisioning finishes or after it fails."""
    text = STARTUP.read_text()
    unit = text.split("cat >/etc/systemd/system/ge-release.service <<'UNIT'\n", 1)[
        1
    ].split("\nUNIT", 1)[0]
    assert "google-startup-scripts.service" in next(
        line for line in unit.splitlines() if line.startswith("After=")
    )
    assert "ConditionPathExists=/run/ge-startup-ready" in unit
    assert text.index("rm -f /run/ge-startup-ready") < text.index(
        "systemctl stop ge-release.service"
    )
    assert (
        text.index("metadata ge-release-script")
        < text.index("touch /run/ge-startup-ready")
        < text.index("systemctl restart --no-block ge-release")
    )
    startup_hash = 'startup_hash="$(metadata ge-startup-hash 2>/dev/null || true)"'
    guest_hash = "/instance/guest-attributes/ge/startup-hash"
    assert startup_hash in text
    assert text.index(startup_hash) < text.index("rm -f /run/ge-startup-ready")
    assert text.index("systemctl restart --no-block ge-release") < text.index(
        guest_hash
    )


def test_missing_openssl_installs_a_reviewed_pin_without_downgrading_the_base() -> None:
    """The June CLI pin is installed only when the VM base has no OpenSSL binary."""
    text = STARTUP.read_text()
    guard = "if ! command -v openssl >/dev/null; then"
    install = text.split(guard, 1)[1].split("\nfi", 1)[0]
    assert "apt-get update" in install
    assert "openssl=3.0.20-1~deb12u2" in install
    assert "jq nftables openssl" not in text


@pytest.mark.parametrize("first_boot", [False, True])
def test_a_failed_private_rename_rolls_back_publication_trust(
    tmp_path: Path, first_boot: bool
) -> None:
    """Failure restores prior trust or removes a first-boot public key."""
    done = _boot_trust(tmp_path, fail_private_move=True, first_boot=first_boot)
    assert done.returncode != 0
    assert not (tmp_path / "release-started").exists()
    for directory, name in [
        ("runner-publications", "runner-publication-public.pem"),
        ("runner-admission", "runner-admission-private.pem"),
    ]:
        path = tmp_path / "ge" / directory / name
        if first_boot:
            assert not path.exists()
        else:
            assert path.read_bytes() == (tmp_path / "previous" / path.name).read_bytes()
        assert not path.with_suffix(path.suffix + ".new").exists()
        assert not path.with_suffix(path.suffix + ".previous").exists()
