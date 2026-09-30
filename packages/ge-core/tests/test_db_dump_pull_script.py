"""infra/db-dumps/pull.sh and install-pull-agent.sh with a fake `gcloud` over a bucket
directory and a fake `launchctl`, in a throwaway HOME."""

from __future__ import annotations

import os
import plistlib
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
PULL = REPO / "infra" / "db-dumps" / "pull.sh"
INSTALL = REPO / "infra" / "db-dumps" / "install-pull-agent.sh"
BUCKET = "general-envs-poc-20260824-db-dumps"

# `storage ls gs://b/ge/**` and `storage cp gs://b/<name> <file>`, as pull.sh calls.
FAKE_GCLOUD = """#!/usr/bin/env bash
set -euo pipefail
echo "$*" >>"$FAKE_ROOT/calls"
case "$1 $2" in
  "storage ls")
    cd "$FAKE_ROOT/bucket"
    names="$(find . -path './ge/*' -type f | sed 's|^[.]/||' | sort)"
    [ -n "$names" ] || {
      echo "ERROR: One or more URLs matched no objects." >&2
      exit 1
    }
    for name in $names; do echo "gs://$FAKE_BUCKET/$name"; done ;;
  "storage cp")
    name="${3#gs://$FAKE_BUCKET/}"
    if grep -qxF "$name" "$FAKE_ROOT/broken" 2>/dev/null; then
      printf 'half' >"$4"
      echo "ERROR: (gcloud.storage.cp) Reauthentication required." >&2
      exit 1
    fi
    cp "$FAKE_ROOT/bucket/$name" "$4" ;;
esac
"""

NIGHT = "ge/2026/09/ge-20260929T053000Z-183b1c2d3e4f"


@dataclass
class Mac:
    root: Path
    env: dict[str, str]

    @property
    def dest(self) -> Path:
        return Path(self.env["GE_DB_DUMP_DEST"])

    def put(self, name: str, body: str) -> None:
        path = self.root / "bucket" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)

    def calls(self) -> list[str]:
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def pull(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(PULL)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text(FAKE_GCLOUD)
    (bin_dir / "gcloud").chmod(0o755)
    (tmp_path / "bucket").mkdir()
    dest = tmp_path / "Backups" / "ge-db-dumps"
    dest.mkdir(parents=True)
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_ROOT": str(tmp_path),
        "FAKE_BUCKET": BUCKET,
        "GE_DB_DUMP_BUCKET": BUCKET,
        "GE_DB_DUMP_DEST": str(dest),
    }
    return Mac(tmp_path, env)


def test_new_dumps_are_copied_under_their_bucket_names(mac: Mac) -> None:
    mac.put(f"{NIGHT}.dump", "dump-bytes")
    mac.put(f"{NIGHT}.json", "{}")

    done = mac.pull()

    assert done.returncode == 0, done.stderr
    assert (mac.dest / f"{NIGHT}.dump").read_text() == "dump-bytes"
    assert (mac.dest / f"{NIGHT}.json").read_text() == "{}"
    assert "copied 2 new object(s)" in done.stdout


def test_a_copy_already_here_is_never_fetched_or_replaced(mac: Mac) -> None:
    mac.put(f"{NIGHT}.dump", "remote")
    local = mac.dest / f"{NIGHT}.dump"
    local.parent.mkdir(parents=True)
    local.write_text("local")

    done = mac.pull()

    assert done.returncode == 0, done.stderr
    assert local.read_text() == "local"
    assert not any(call.startswith("storage cp") for call in mac.calls())


def test_nothing_local_is_deleted_when_the_bucket_no_longer_has_it(mac: Mac) -> None:
    mac.put(f"{NIGHT}.dump", "dump-bytes")
    assert mac.pull().returncode == 0
    (mac.root / "bucket" / f"{NIGHT}.dump").unlink()
    mac.put("ge/2026/09/ge-20260930T053000Z-183b1c2d3e4f.dump", "next")

    done = mac.pull()

    assert done.returncode == 0, done.stderr
    assert (mac.dest / f"{NIGHT}.dump").read_text() == "dump-bytes"
    assert (mac.dest / "ge/2026/09/ge-20260930T053000Z-183b1c2d3e4f.dump").exists()


def test_a_missing_destination_logs_and_fails_without_creating_it(mac: Mac) -> None:
    mac.put(f"{NIGHT}.dump", "dump-bytes")
    unmounted = mac.root / "Volumes" / "Backup4TB" / "ge-db-dumps"
    mac.env["GE_DB_DUMP_DEST"] = str(unmounted)

    done = mac.pull()

    assert done.returncode == 1
    assert "is missing (drive not mounted?)" in done.stdout
    assert not unmounted.parent.exists()
    assert mac.calls() == []


def test_a_failed_copy_fails_the_run_and_leaves_no_partial_file(mac: Mac) -> None:
    mac.put(f"{NIGHT}.dump", "dump-bytes")
    mac.put(f"{NIGHT}.json", "{}")
    (mac.root / "broken").write_text(f"{NIGHT}.dump\n")

    done = mac.pull()

    assert done.returncode == 1
    assert (mac.dest / f"{NIGHT}.json").exists()
    assert sorted(p.name for p in (mac.dest / "ge/2026/09").iterdir()) == [
        f"{NIGHT.rsplit('/', 1)[1]}.json"
    ]


def test_a_failed_copy_logs_what_gcloud_said(mac: Mac) -> None:
    """Opus review: an unattended failure must say why without a manual rerun."""
    mac.put(f"{NIGHT}.dump", "dump-bytes")
    (mac.root / "broken").write_text(f"{NIGHT}.dump\n")

    done = mac.pull()

    assert done.returncode == 1
    assert "Reauthentication required" in done.stdout + done.stderr


def test_the_bucket_is_named_by_the_agent_not_the_script(mac: Mac) -> None:
    """Opus review: Terraform's db_dump_bucket output is the one bucket name."""
    del mac.env["GE_DB_DUMP_BUCKET"]

    done = mac.pull()

    assert done.returncode == 2
    assert "GE_DB_DUMP_BUCKET" in done.stderr
    assert mac.calls() == []


def test_copies_are_readable_only_by_this_user(mac: Mac) -> None:
    """Dumps hold user emails; the copy must not be group or world readable."""
    mac.put(f"{NIGHT}.dump", "dump-bytes")

    done = mac.pull()

    assert done.returncode == 0, done.stderr
    copied = mac.dest / f"{NIGHT}.dump"
    assert copied.stat().st_mode & 0o077 == 0
    assert copied.parent.stat().st_mode & 0o077 == 0


def test_an_empty_bucket_is_not_an_error(mac: Mac) -> None:
    done = mac.pull()

    assert done.returncode == 0, done.stderr
    assert "no dumps" in done.stdout


def _install(mac: Mac) -> subprocess.CompletedProcess[str]:
    fake_launchctl = mac.root / "bin" / "launchctl"
    fake_launchctl.write_text(f'#!/bin/sh\necho "$*" >>{mac.root}/launchctl\n')
    fake_launchctl.chmod(0o755)
    return subprocess.run(
        ["bash", str(INSTALL)],
        env=mac.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_the_agent_runs_a_copy_of_pull_nightly_with_the_chosen_folder(mac: Mac) -> None:
    done = _install(mac)

    assert done.returncode == 0, done.stderr
    home = Path(mac.env["HOME"])
    plist_path = (
        home / "Library/LaunchAgents/com.general-environments.ge-db-dumps-pull.plist"
    )
    agent = plistlib.loads(plist_path.read_bytes())
    script = home / "Library/Application Support/ge-db-dumps/pull.sh"
    assert agent["ProgramArguments"] == ["/bin/bash", str(script)]
    assert script.read_bytes() == PULL.read_bytes()
    assert (
        agent["EnvironmentVariables"]["GE_DB_DUMP_DEST"] == mac.env["GE_DB_DUMP_DEST"]
    )
    assert agent["EnvironmentVariables"]["GE_DB_DUMP_BUCKET"] == BUCKET
    assert agent["EnvironmentVariables"]["PATH"].startswith(f"{mac.root / 'bin'}:")
    assert agent["StartCalendarInterval"] == {"Hour": 8, "Minute": 0}
    launchctl = (mac.root / "launchctl").read_text().splitlines()
    assert launchctl[-1] == f"bootstrap gui/{os.getuid()} {plist_path}"


def test_installing_never_creates_a_custom_folder(mac: Mac) -> None:
    unmounted = mac.root / "Volumes" / "Backup4TB" / "ge-db-dumps"
    mac.env["GE_DB_DUMP_DEST"] = str(unmounted)

    done = _install(mac)

    assert done.returncode == 0, done.stderr
    assert not unmounted.parent.exists()
    assert "does not exist now" in done.stderr


def test_installing_creates_the_default_folder(mac: Mac) -> None:
    del mac.env["GE_DB_DUMP_DEST"]

    done = _install(mac)

    assert done.returncode == 0, done.stderr
    assert (Path(mac.env["HOME"]) / "Backups" / "ge-db-dumps").is_dir()


def test_the_installer_names_the_bucket_terraform_created(mac: Mac) -> None:
    """Opus review: the bucket comes from Terraform's output, not a literal."""
    fake = mac.root / "bin" / "terraform"
    fake.write_text(
        '#!/bin/sh\necho "$*" >>"$FAKE_ROOT/terraform"\nprintf renamed-db-dumps\n'
    )
    fake.chmod(0o755)
    del mac.env["GE_DB_DUMP_BUCKET"]

    done = _install(mac)

    assert done.returncode == 0, done.stderr
    plist = (
        mac.root
        / "home/Library/LaunchAgents/com.general-environments.ge-db-dumps-pull.plist"
    )
    agent = plistlib.loads(plist.read_bytes())
    assert agent["EnvironmentVariables"]["GE_DB_DUMP_BUCKET"] == "renamed-db-dumps"
    assert "output -raw db_dump_bucket" in (mac.root / "terraform").read_text()
