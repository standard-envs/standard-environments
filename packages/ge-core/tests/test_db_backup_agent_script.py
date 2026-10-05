"""infra/db-dumps/nightly.sh and install-backup-agent.sh with fake `dump.sh`, `gcloud`,
`osascript`, `terraform` and `launchctl`, in a throwaway HOME."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
NIGHTLY = REPO / "infra" / "db-dumps" / "nightly.sh"
DUMP = REPO / "infra" / "db-dumps" / "dump.sh"
INSTALL = REPO / "infra" / "db-dumps" / "install-backup-agent.sh"
INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
CAS = "general-envs-poc-20260824-cas"
DUMP_ACCOUNT = "ge-dev-db-dump@general-envs-poc-20260824.iam.gserviceaccount.com"
DUMP_USER = "ge-dev-db-dump@general-envs-poc-20260824.iam"
LABEL = "com.general-environments.ge-backup"

# Each fake records its argv; FAKE_FAIL names the fakes that exit 1.
RECORDER = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >>"$FAKE_ROOT/calls"
case " ${FAKE_FAIL:-} " in *" $(basename "$0") "*) exit 1 ;; esac
"""

TERRAFORM = f"""#!/usr/bin/env bash
echo "terraform $*" >>"$FAKE_ROOT/calls"
case "${{@: -1}}" in
  instance_connection_name) printf '{INSTANCE}' ;;
  db_dump_database_user) printf '{DUMP_USER}' ;;
  db_dump_service_account) printf '{DUMP_ACCOUNT}' ;;
esac
"""


@dataclass
class Mac:
    """A throwaway HOME plus the fake tools on its PATH."""

    root: Path
    env: dict[str, str]

    def calls(self) -> list[str]:
        """The argv lines the fakes recorded, in order."""
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def run(self, script: Path) -> subprocess.CompletedProcess[str]:
        """Run *script* with this Mac's environment."""
        return subprocess.run(
            ["bash", str(script)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


def _fake(directory: Path, name: str, body: str = RECORDER) -> None:
    """Write an executable fake tool *name* into *directory*."""
    (directory / name).write_text(body)
    (directory / name).chmod(0o755)


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    """Every tool faked, and nightly.sh copied next to a fake dump.sh."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("gcloud", "osascript", "launchctl", "cloud-sql-proxy"):
        _fake(bin_dir, tool)
    for tool in ("pg_dump", "pg_restore", "psql"):
        _fake(bin_dir, tool)
    _fake(bin_dir, "terraform", TERRAFORM)
    # nightly.sh runs the dump.sh beside it, so its copy sits next to a fake.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(NIGHTLY, scripts / "nightly.sh")
    _fake(scripts, "dump.sh")
    (tmp_path / "ge-cas").mkdir()
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_ROOT": str(tmp_path),
        "GE_BACKUP_CAS_BUCKET": CAS,
        "GE_BACKUP_CAS_DEST": str(tmp_path / "ge-cas"),
    }
    return Mac(tmp_path, env)


# -- nightly.sh ----------------------------------------------------------------


def test_a_night_dumps_then_copies_only_new_cas_objects(mac: Mac) -> None:
    """A good night runs the dump, then rsyncs the CAS bucket into its folder."""
    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert mac.calls() == [
        "dump.sh ",
        f"gcloud storage rsync --recursive gs://{CAS} {mac.root / 'ge-cas'}",
    ]
    assert "backup complete" in done.stdout


def test_a_failed_dump_still_copies_the_cas_and_notifies(mac: Mac) -> None:
    """A failed dump still runs the CAS copy, then fails the night and notifies."""
    mac.env["FAKE_FAIL"] = "dump.sh"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    calls = mac.calls()
    assert any(call.startswith("gcloud storage rsync") for call in calls)
    assert any(
        call.startswith("osascript") and "database dump failed" in call
        for call in calls
    )


def test_a_failed_cas_copy_fails_the_night_and_notifies(mac: Mac) -> None:
    """A failed CAS copy fails the night with a notification."""
    mac.env["FAKE_FAIL"] = "gcloud"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert any(
        call.startswith("osascript") and "CAS copy failed" in call
        for call in mac.calls()
    )


def test_a_damaged_local_copy_is_not_protected_by_no_clobber(mac: Mac) -> None:
    """PR 703 review: rsync re-copies a local file whose size or mtime differs."""
    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    rsync = [call for call in mac.calls() if call.startswith("gcloud")]
    assert rsync and "--no-clobber" not in rsync[0]


def test_copied_cas_files_are_readable_only_by_this_user(mac: Mac) -> None:
    """PR 703 review: run data copied from the private CAS stays private."""
    _fake(
        mac.root / "bin",
        "gcloud",
        '#!/usr/bin/env bash\necho run-output >"${@: -1}/object"\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert (mac.root / "ge-cas" / "object").stat().st_mode & 0o077 == 0


def test_a_missing_cas_folder_is_never_created_or_synced(mac: Mac) -> None:
    """A missing CAS folder (an unmounted drive) is neither created nor synced."""
    unmounted = mac.root / "Volumes" / "Backup4TB" / "ge-cas"
    mac.env["GE_BACKUP_CAS_DEST"] = str(unmounted)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not unmounted.parent.exists()
    assert not any(call.startswith("gcloud") for call in mac.calls())


# -- install-backup-agent.sh ---------------------------------------------------


def _agent(mac: Mac) -> dict:
    """The launchd plist the installer wrote."""
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    return plistlib.loads(plist.read_bytes())


def test_the_agent_runs_copies_of_the_scripts_nightly_with_terraforms_names(
    mac: Mac,
) -> None:
    """The plist runs installed script copies at 04:00 with Terraform's names."""
    del mac.env["GE_BACKUP_CAS_BUCKET"], mac.env["GE_BACKUP_CAS_DEST"]

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    home = Path(mac.env["HOME"])
    support = home / "Library/Application Support/ge-backup"
    agent = _agent(mac)
    assert agent["ProgramArguments"] == ["/bin/bash", str(support / "nightly.sh")]
    assert (support / "nightly.sh").read_bytes() == NIGHTLY.read_bytes()
    assert (support / "dump.sh").read_bytes() == DUMP.read_bytes()
    env = agent["EnvironmentVariables"]
    assert env["GE_DB_DUMP_INSTANCE"] == INSTANCE
    assert env["GE_DB_DUMP_USER"] == DUMP_USER
    assert env["GE_DB_DUMP_IMPERSONATE"] == DUMP_ACCOUNT
    assert env["GE_BACKUP_CAS_BUCKET"] == CAS
    assert env["GE_DB_DUMP_DEST"] == str(home / "Backups/ge-db")
    assert env["GE_BACKUP_CAS_DEST"] == str(home / "Backups/ge-cas")
    assert env["PATH"].startswith(f"{mac.root / 'bin'}:")
    assert agent["StartCalendarInterval"] == {"Hour": 4, "Minute": 0}
    launchctl = [call for call in mac.calls() if call.startswith("launchctl")]
    plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    assert launchctl[-1] == f"launchctl bootstrap gui/{os.getuid()} {plist}"


def test_installing_creates_the_default_folders(mac: Mac) -> None:
    """The installer creates both default folders, mode 0700."""
    del mac.env["GE_BACKUP_CAS_DEST"]

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    home = Path(mac.env["HOME"])
    for folder in (home / "Backups/ge-db", home / "Backups/ge-cas"):
        assert folder.is_dir() and folder.stat().st_mode & 0o777 == 0o700


def test_installing_makes_an_existing_default_folder_private(mac: Mac) -> None:
    """PR 703 review: `mkdir -p` keeps an existing mode, so the installer sets it."""
    del mac.env["GE_BACKUP_CAS_DEST"]
    old = Path(mac.env["HOME"]) / "Backups/ge-cas"
    old.mkdir(parents=True)
    old.chmod(0o755)

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    assert old.stat().st_mode & 0o777 == 0o700


def test_the_agent_finds_the_python_the_installer_used(mac: Mac) -> None:
    """PR 703 review: dump.sh runs python3, so its folder is on the agent's PATH."""
    pybin = mac.root / "pybin"
    pybin.mkdir()
    _fake(pybin, "python3", f'#!/bin/sh\nexec {shutil.which("python3")} "$@"\n')
    mac.env["PATH"] = f"{pybin}:{mac.env['PATH']}"

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    assert str(pybin) in _agent(mac)["EnvironmentVariables"]["PATH"].split(":")


def test_installing_never_creates_a_custom_folder(mac: Mac) -> None:
    """A custom folder that does not exist is left alone, with a note."""
    unmounted = mac.root / "Volumes" / "Backup4TB" / "ge-db"
    mac.env["GE_DB_DUMP_DEST"] = str(unmounted)

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    assert not unmounted.parent.exists()
    assert "does not exist now" in done.stderr


def test_a_missing_tool_refuses_before_installing_anything(mac: Mac) -> None:
    """A tool missing from PATH stops the install before any plist is written."""
    (mac.root / "bin" / "cloud-sql-proxy").unlink()

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "cloud-sql-proxy is not on PATH" in done.stderr
    assert not (Path(mac.env["HOME"]) / "Library/LaunchAgents").exists()
