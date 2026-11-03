"""A boot rerun restarts cloudflared only when its token, unit or version changed."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
STARTUP = ROOT / "infra/main-vm/startup.sh"
PINNED = "2026.1.0"


def _block(text: str, start: str, end: str, *, keep_end: bool = False) -> str:
    """Return the script from the line starting ``start`` up to ``end``."""
    assert start in text and end in text.split(start, 1)[1]
    body, _ = text.split(start, 1)[1].split(end, 1)
    return start + body + (end if keep_end else "")


def _tunnel_script(tmp_path: Path) -> str:
    """Return the boot script's cloudflared blocks, rooted in ``tmp_path``."""
    text = STARTUP.read_text()
    blocks = [
        _block(text, "# Cloudflare's own release package", "\nif ! blkid"),
        _block(text, "# The tunnel's ingress", "\n# What a release trusts"),
        _block(text, "if ((tunnel)); then", "\nfi\n", keep_end=True),
    ]
    root = tmp_path / "root"
    script = "\n".join(blocks[:2]) + "\n${FAIL_BEFORE_START:+false}\n" + blocks[2]
    script = script.replace("/etc/", f"{root}/etc/").replace("/run/", f"{root}/run/")
    log = tmp_path / "calls"
    stubs = (
        "set -euo pipefail\numask 077\n"
        f"CLOUDFLARED_VERSION={PINNED}\nCLOUDFLARED_SHA256=0\n"
        f"secret() {{ cat '{tmp_path}/secrets/'$1; }}\n"
        'cloudflared() { echo "cloudflared version $INSTALLED (built 2026)"; }\n'
        f"mktemp() {{ echo '{tmp_path}/cloudflared.deb'; }}\n"
        "curl() { :; }\nsha256sum() { cat >/dev/null; }\n"
        f"apt-get() {{ echo \"apt-get $*\" >>'{log}'; [[ -z $APT_FAILS ]]; }}\n"
        f"systemctl() {{ echo \"systemctl $*\" >>'{log}'; "
        "[[ $1 != is-active || $ACTIVE == 1 ]]; }\n"
    )
    (root / "etc/systemd/system").mkdir(parents=True, exist_ok=True)
    (root / "run").mkdir(exist_ok=True)
    return stubs + script


def _boot(
    tmp_path: Path,
    *,
    token: str,
    installed: str,
    active: bool,
    fail: bool = False,
    apt_fails: bool = False,
) -> list[str]:
    """Run the tunnel blocks once and return the commands they called.

    ``fail`` stops it before the tunnel start, as a later failed secret read would."""
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "ge-main-cloudflared-token").write_text(token)
    log = tmp_path / "calls"
    log.unlink(missing_ok=True)
    done = subprocess.run(
        ["bash", "-c", _tunnel_script(tmp_path)],
        env={
            **os.environ,
            "INSTALLED": installed,
            "ACTIVE": "1" if active else "0",
            "FAIL_BEFORE_START": "1" if fail else "",
            "APT_FAILS": "1" if apt_fails else "",
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode == (1 if fail or apt_fails else 0), done.stderr
    return log.read_text().splitlines() if log.exists() else []


def test_first_boot_installs_and_starts_the_tunnel(tmp_path: Path) -> None:
    """A VM with no tunnel yet installs the pinned package and starts it."""
    calls = _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    assert any(call.startswith("apt-get install") for call in calls)
    assert "systemctl restart cloudflared" in calls


def test_rerun_with_nothing_changed_leaves_the_running_tunnel_up(
    tmp_path: Path,
) -> None:
    """A rerun for a compose or env change must not drop the tunnel."""
    _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    calls = _boot(tmp_path, token="eyJhIjoiMSJ9", installed=PINNED, active=True)
    assert "systemctl enable cloudflared" in calls
    assert "systemctl restart cloudflared" not in calls


@pytest.mark.parametrize(
    ("token", "installed", "active"),
    [
        ("eyJhIjoiMiJ9", PINNED, True),
        ("eyJhIjoiMSJ9", "2025.9.0", True),
        ("eyJhIjoiMSJ9", PINNED, False),
    ],
    ids=["new-token", "new-version", "stopped"],
)
def test_rerun_restarts_the_tunnel_when_it_needs_to(
    tmp_path: Path, token: str, installed: str, active: bool
) -> None:
    """A new token, a new package or a stopped service still gets a restart."""
    _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    calls = _boot(tmp_path, token=token, installed=installed, active=active)
    assert "systemctl restart cloudflared" in calls


def test_a_changed_unit_restarts_the_tunnel(tmp_path: Path) -> None:
    """An older unit file on disk is replaced and the tunnel restarted onto it."""
    _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    unit = tmp_path / "root/etc/systemd/system/cloudflared.service"
    unit.write_text(unit.read_text().replace("RestartSec=5", "RestartSec=1"))
    calls = _boot(tmp_path, token="eyJhIjoiMSJ9", installed=PINNED, active=True)
    assert "RestartSec=5" in unit.read_text()
    assert "systemctl restart cloudflared" in calls


@pytest.mark.parametrize(
    ("token", "installed"),
    [("eyJhIjoiMiJ9", PINNED), ("eyJhIjoiMSJ9", "2025.9.0")],
    ids=["new-token", "new-version"],
)
def test_a_boot_that_failed_after_the_change_restarts_on_its_rerun(
    tmp_path: Path, token: str, installed: str
) -> None:
    """A rerun after a failed boot finds identical files but still owes the restart."""
    _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    failed = _boot(tmp_path, token=token, installed=installed, active=True, fail=True)
    assert "systemctl restart cloudflared" not in failed
    calls = _boot(tmp_path, token=token, installed=PINNED, active=True)
    assert "systemctl restart cloudflared" in calls
    again = _boot(tmp_path, token=token, installed=PINNED, active=True)
    assert "systemctl restart cloudflared" not in again


def test_an_install_that_exits_non_zero_still_owes_the_restart(tmp_path: Path) -> None:
    """dpkg can unpack the new binary and then fail; the rerun must restart onto it."""
    _boot(tmp_path, token="eyJhIjoiMSJ9", installed="", active=False)
    _boot(
        tmp_path,
        token="eyJhIjoiMSJ9",
        installed="2025.9.0",
        active=True,
        apt_fails=True,
    )
    calls = _boot(tmp_path, token="eyJhIjoiMSJ9", installed=PINNED, active=True)
    assert "systemctl restart cloudflared" in calls
