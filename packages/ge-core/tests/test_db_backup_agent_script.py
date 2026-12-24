"""infra/db-dumps/nightly.sh and install-backup-agent.sh with fake `dump.sh`, `gcloud`,
`osascript`, `terraform` and `launchctl`, in a throwaway HOME."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import plistlib
import select
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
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
[ -e /dev/fd/8 ] && echo "$(basename "$0") holds the lock fd" >>"$FAKE_ROOT/calls"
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


# A bucket folder behind `storage rsync`, `cp` and `objects describe`. As the real one,
# rsync stamps each copy with the object's creation time and compares size and mtime.
CREATED = 1787979552
# A script that waits for a stuck download, not stopping it, runs out of time first.
SCRIPT_SECONDS, DOWNLOAD_SECONDS = 30, 60
BUCKET_GCLOUD = """#!{python}
import os, shutil, sys
args = sys.argv[1:]
root = os.environ["FAKE_ROOT"]
with open(os.path.join(root, "calls"), "a") as log:
    log.write("gcloud " + " ".join(args) + "\\n")
bucket = os.path.join(root, "bucket")
rewrite = os.environ.get("FAKE_REWRITE")
prefix = f"gs://{{os.environ['FAKE_BUCKET']}}/sha256/"
# Keys nest as production writes them: sha256/ab/cd/<digest>.
keys = sorted(
    os.path.relpath(os.path.join(top, name), bucket)
    for top, _, names in os.walk(bucket) for name in names
)
if args[:3] == ["storage", "objects", "list"]:
    if os.environ.get("FAKE_DRYRUN_FREE_GIB"):
        with open(os.path.join(root, "free-gib"), "w") as free:
            free.write(os.environ["FAKE_DRYRUN_FREE_GIB"])
    for key in keys:
        size = os.path.getsize(os.path.join(bucket, key))
        size = os.environ.get("FAKE_LISTED_BYTES", size)
        version = "\\t17" if "generation" in args[-1] else ""
        print(f"sha256/{{key}}\\t{{size}}\\t2026-08-29T04:59:12+0000{{version}}")
        if rewrite:
            path = os.path.join(bucket, key)
            if rewrite == "retained":
                shutil.copy(path, path + "#17")
            with open(path, "ab") as current:
                current.write(b"larger generation")
    sys.exit(0)
stage = "repair" if args[1] == "cp" else "cas" if "--no-clobber" in args else "mirror"
if os.environ.get("FAKE_STOP_AT") == stage:
    import signal
    signal.alarm({download_seconds})
    with open(os.path.join(root, "started"), "w") as ready:
        print(os.getpid(), file=ready)
    signal.pause()
if args[:2] == ["storage", "cp"]:
    key = args[2].removeprefix(prefix)
    if not rewrite:
        key = key.removesuffix("#17")
    source = os.path.join(bucket, key)
    if not os.path.isfile(source):
        sys.exit(1)
    shutil.copy(source, args[3])
    if os.environ.get("FAKE_STALL"):
        import signal
        signal.alarm({download_seconds})
        print(os.getpid(), flush=True)
    if os.environ.get("FAKE_COPY_FREE_GIB"):
        with open(os.path.join(root, "free-gib"), "w") as free:
            free.write(os.environ["FAKE_COPY_FREE_GIB"])
    if os.environ.get("FAKE_STALL"):
        signal.pause()
    sys.exit(0)
dest = args[-1]
mirror = args[-2].removeprefix("gs://")
if not mirror.endswith("/sha256"):
    # A mirror: copied as-is; a changed file replaces the local one unless --no-clobber.
    src = os.path.join(root, "mirror-src", mirror)
    for top, _, names in os.walk(src):
        for name in names:
            source = os.path.join(top, name)
            local = os.path.join(dest, os.path.relpath(source, src))
            same = os.path.exists(local) and (
                open(local, "rb").read() == open(source, "rb").read()
            )
            if os.path.exists(local) and ("--no-clobber" in args or same):
                continue
            os.makedirs(os.path.dirname(local), exist_ok=True)
            shutil.copy(source, local)
    sys.exit(0)
for key in keys:
    source, local = os.path.join(bucket, key), os.path.join(dest, key)
    same = os.path.exists(local) and os.path.getsize(local) == os.path.getsize(source)
    if os.path.exists(local) and (
        "--no-clobber" in args or (same and int(os.path.getmtime(local)) == {created})
    ):
        continue
    if "--dry-run" in args:
        if not os.environ.get("FAKE_QUIET"):
            print(f"Would copy {{prefix}}{{key}}#17 to file://{{local}}")
    else:
        os.makedirs(os.path.dirname(local), exist_ok=True)
        shutil.copy(source, local)
        os.utime(local, ({created}, {created}))
        if not os.environ.get("FAKE_QUIET"):
            print(f"Copying {{prefix}}{{key}} to file://{{local}}", file=sys.stderr)
"""

GOOD = b"task bundle bytes"
NAME = hashlib.sha256(GOOD).hexdigest()
RUN_OUTPUT = hashlib.sha256(b"run-output").hexdigest()


@dataclass
class Mac:
    """A throwaway HOME plus the fake tools on its PATH."""

    root: Path
    env: dict[str, str]

    def calls(self) -> list[str]:
        """The argv lines the fakes recorded, in order."""
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def run(
        self, script: Path, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run *script* with this Mac's environment, from *cwd* when given."""
        return subprocess.run(
            ["bash", str(script)],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=SCRIPT_SECONDS,
            check=False,
        )


def _fake(directory: Path, name: str, body: str = RECORDER) -> None:
    """Write an executable fake tool *name* into *directory*."""
    (directory / name).write_text(body)
    (directory / name).chmod(0o755)


@pytest.fixture
def mac(tmp_path: Path, script_env: Callable[[dict[str, str]], dict[str, str]]) -> Mac:
    """Every tool faked, nightly.sh beside a fake dump.sh; BASH_ENV swaps the external
    sleep for a virtual second, so watched_copy's loop spins while a fake copy lives."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("gcloud", "osascript", "launchctl", "cloud-sql-proxy"):
        _fake(bin_dir, tool)
    for tool in ("pg_dump", "pg_restore", "psql"):
        _fake(bin_dir, tool)
    _fake(bin_dir, "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    _fake(bin_dir, "terraform", TERRAFORM)
    # nightly.sh runs the dump.sh beside it, so its copy sits next to a fake.
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(NIGHTLY, scripts / "nightly.sh")
    _fake(scripts, "dump.sh")
    (tmp_path / "ge-cas").mkdir()
    (tmp_path / "ge-mirror").mkdir()
    # Review (2026-12-09): the spin is nightly.sh's own sampling loop, ending with each
    # fake copy; a timed sleep would be a poll in the test (Code rule 10, STA-656).
    (tmp_path / "bash_env").write_text("sleep() { :; }\n")
    env = script_env(
        {
            "BASH_ENV": str(tmp_path / "bash_env"),
            "HOME": str(tmp_path / "home"),
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "FAKE_ROOT": str(tmp_path),
            "GE_BACKUP_CAS_BUCKET": CAS,
            "GE_BACKUP_CAS_DEST": str(tmp_path / "ge-cas"),
            "GE_BACKUP_MIRROR_DEST": str(tmp_path / "ge-mirror"),
            "GE_BACKUP_MIN_FREE_GB": "0",
        }
    )
    return Mac(tmp_path, env)


# -- nightly.sh ----------------------------------------------------------------


def test_a_night_dumps_then_copies_only_new_cas_objects(mac: Mac) -> None:
    """A good night runs the dump, copies new CAS objects, then lists changed ones."""
    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    cas = f"gs://{CAS}/sha256 {mac.root / 'ge-cas' / 'sha256'}"
    assert mac.calls() == [
        "dump.sh ",
        f"gcloud storage rsync --recursive --no-clobber {cas}",
        "gcloud holds the lock fd",
        f"gcloud storage objects list gs://{CAS}/sha256/** "
        "--format=value(name,size,creation_time,generation)",
    ]
    assert "backup complete" in done.stdout


@pytest.fixture
def operator_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set operator values before the script fixture is constructed."""
    monkeypatch.setenv("GE_BACKUP_MIRRORS", "example-batch/jobs")
    monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")


def test_operator_settings_do_not_reach_the_backup_script(
    operator_settings: None, mac: Mac
) -> None:
    """Parent settings outside the test environment do not reach the dump."""
    _fake(
        mac.root / "scripts",
        "dump.sh",
        '#!/bin/sh\n[ -z "${GE_BACKUP_MIRRORS:-}${PGHOSTADDR:-}" ]\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert "backup complete" in done.stdout


def test_nightly_uses_the_pytest_python_without_a_system_python(mac: Mac) -> None:
    """A managed Python remains available when system directories lack python3."""
    tools = mac.root / "system-tools"
    tools.mkdir()
    for name in (
        "bash",
        "dirname",
        "date",
        "df",
        "awk",
        "sort",
        "find",
        "mkdir",
        "mktemp",
        "mv",
        "rm",
        "basename",
        "head",
        "comm",
    ):
        executable = shutil.which(name)
        assert executable is not None
        (tools / name).symlink_to(executable)
    mac.env["PATH"] = f"{mac.root / 'bin'}:{tools}"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert "backup complete" in done.stdout


def _bucket(mac: Mac, cloud: bytes, local: bytes | None) -> Path:
    """Serve *cloud* at NAME from a fake bucket, with *local* already on the Mac."""
    script = BUCKET_GCLOUD.format(
        python=sys.executable, created=CREATED, download_seconds=DOWNLOAD_SECONDS
    )
    _fake(mac.root / "bin", "gcloud", script)
    mac.env["FAKE_BUCKET"] = CAS
    key = Path(NAME[:2]) / NAME[2:4] / NAME  # production's sha256/ab/cd/<digest>
    (mac.root / "bucket" / key).parent.mkdir(parents=True)
    (mac.root / "bucket" / key).write_bytes(cloud)
    copy = mac.root / "ge-cas" / "sha256" / key
    copy.parent.mkdir(parents=True)
    if local is not None:
        copy.write_bytes(local)
    return copy


def test_a_new_cas_object_is_copied(mac: Mac) -> None:
    """An object the Mac lacks is copied on the first pass."""
    copy = _bucket(mac, GOOD, None)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert copy.read_bytes() == GOOD


def test_a_changed_cloud_object_never_replaces_a_verified_local_copy(mac: Mac) -> None:
    """PR 703 security review: a good backup survives a cloud object rewritten."""
    copy = _bucket(mac, b"rewritten in the cloud", GOOD)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert copy.read_bytes() == GOOD
    assert "differs from the verified local copy" in done.stdout + done.stderr
    assert any(call.startswith("osascript") for call in mac.calls())


def test_a_damaged_local_copy_is_repaired_with_verified_bytes(mac: Mac) -> None:
    """PR 703 review: a truncated copy is re-fetched once the bytes match the name."""
    copy = _bucket(mac, GOOD, GOOD[:4])

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert copy.read_bytes() == GOOD
    assert [p.name for p in copy.parent.iterdir()] == [NAME]


def test_a_new_object_whose_bytes_fail_its_name_never_enters_the_backup(
    mac: Mac,
) -> None:
    """PR 703 security review: a first copy is hashed before the night counts it."""
    copy = _bucket(mac, b"wrong bytes under a good name", None)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not copy.exists()
    assert "did not hash to its name" in done.stdout + done.stderr


def test_an_unchecked_copy_left_by_a_killed_run_is_checked_next_night(mac: Mac) -> None:
    """A killed run's marker stays, so its copies are hashed by the next night."""
    copy = _bucket(mac, b"wrong bytes", b"wrong bytes")
    os.utime(copy, (CREATED, CREATED))
    before = mac.root / "ge-cas" / ".ge-cas-before"
    before.write_text("")  # the killed run's listing, taken before its copy

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not copy.exists() and not before.exists()


def test_first_copies_are_checked_whatever_gcloud_prints(mac: Mac) -> None:
    """PR 703 review: new files are found on disk, not in gcloud's progress lines."""
    copy = _bucket(mac, b"wrong bytes under a good name", None)
    mac.env["FAKE_QUIET"] = "1"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not copy.exists()


def test_first_copies_are_checked_whatever_the_disk_clock_records(mac: Mac) -> None:
    """PR 703 review: on a coarse-timestamp drive a copy can tie a marker's time."""
    copy = _bucket(mac, b"wrong bytes under a good name", None)
    # A leftover time marker not older than the copy, as a 2 s clock can make it.
    marker = mac.root / "ge-cas" / ".ge-cas-since"
    marker.touch()
    os.utime(marker, (time.time() + 3600, time.time() + 3600))

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not copy.exists()


def test_a_damaged_copy_is_repaired_whatever_rsync_prints(mac: Mac) -> None:
    """PR 703 review: repair candidates come from the object listing, not prose."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    mac.env["FAKE_QUIET"] = "1"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert copy.read_bytes() == GOOD


def test_a_failed_inventory_fails_the_night_and_keeps_the_before_list(mac: Mac) -> None:
    """PR 703 review: a listing that cannot be read never passes for 'nothing new'."""
    _bucket(mac, b"wrong bytes under a good name", None)
    before = mac.root / "ge-cas" / ".ge-cas-before"
    before.write_text("")
    before.chmod(0o000)
    try:
        done = mac.run(mac.root / "scripts" / "nightly.sh")
    finally:
        before.chmod(0o600)

    assert done.returncode == 1
    assert before.exists()


def test_a_failed_baseline_stops_before_copy(mac: Mac) -> None:
    """A baseline that cannot be published must not leave unchecked copies."""
    copy = _bucket(mac, b"wrong bytes", None)
    (mac.root / "ge-cas" / ".ge-cas-before").mkdir()

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not copy.exists()
    assert not any("storage rsync" in call for call in mac.calls())


def test_a_baseline_left_by_an_interrupted_scan_is_reused(mac: Mac) -> None:
    """A later run removes an incomplete baseline after publishing its own."""
    _bucket(mac, GOOD, None)
    interrupted = mac.root / "ge-cas" / ".ge-cas-before.new"
    interrupted.write_text("incomplete listing\n")

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    assert not interrupted.exists()


def test_a_leftover_repair_file_is_removed_even_when_the_disk_is_low(mac: Mac) -> None:
    """PR 703 review: cleanup runs before the floor check that may skip the copy."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    _free(mac, 40)
    stale = mac.root / "ge-cas" / "sha256" / f".{NAME}.k2j4h1"
    stale.parent.mkdir()
    stale.write_bytes(b"half a download")

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not stale.exists()


def test_a_repair_never_touches_another_runs_temporary_file(mac: Mac) -> None:
    """PR 703 review: overlapping runs each repair through their own temporary file."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    other = copy.parent / f"{NAME}.partial"
    other.write_bytes(b"another run's download")

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert copy.read_bytes() == GOOD
    assert other.read_bytes() == b"another run's download"


def test_only_the_copier_holds_the_cas_lock(mac: Mac) -> None:
    """PR 703 review: a copy still writing keeps the folder; nothing else holds it."""
    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    calls = mac.calls()
    holders = [calls[i - 1] for i, c in enumerate(calls) if "holds the lock fd" in c]
    assert len(holders) == 1 and "--no-clobber" in holders[0]


@pytest.mark.parametrize(
    ("stage", "number", "stop"),
    [("cas", "1", "INT"), ("repair", "2", "TERM"), ("mirror", "3", "HUP")],
)
def test_shutdown_before_copy_pid_capture(
    mac: Mac, stage: str, number: str, stop: str
) -> None:
    """A signal between launch and PID capture must stop the child before Bash exits.
    SIGINT is reset first: Bash cannot trap a signal ignored on entry."""
    _bucket(mac, GOOD, GOOD[:4])
    mac.env.update(
        GE_BACKUP_MIRRORS="batch/jobs", FAKE_STOP_AT=stage, NUMBER=number, STOP=stop
    )
    os.mkfifo(mac.root / "started")
    # At the PID assignment, wait for the selected downloader to announce itself.
    (mac.root / "bash_env").write_text(
        r"""
sleep() { :; }
set -T
launch=0
trap 'if [[ $BASH_COMMAND == "copier=\$!" ]]; then
    launch=$((launch + 1))
    if [[ $launch == "$NUMBER" ]]; then
        trap - DEBUG
        read -r pid <"$FAKE_ROOT/started"
        echo "$pid" >"$FAKE_ROOT/pid"
        kill -s "$STOP" "$$"
    fi
fi' DEBUG
"""
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, signal, sys\n"
            "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
            "os.execvp('bash', sys.argv[1:])",
            "bash",
            str(mac.root / "scripts" / "nightly.sh"),
        ],
        env=mac.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=SCRIPT_SECONDS,
    )
    child = int((mac.root / "pid").read_text())
    try:
        assert result.returncode == 143
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child, signal.SIGTERM)


def test_a_stopped_run_takes_its_copy_down_with_it(mac: Mac) -> None:
    """PR 703 review: SIGTERM never leaves a copy running once the run has exited."""
    read, write = os.pipe()
    started = fcntl.fcntl(write, fcntl.F_DUPFD, 10)  # never the script's lock fds 7, 8
    os.close(write)
    _fake(
        mac.root / "bin",
        "gcloud",
        f'#!/bin/sh\ncase "$*" in *no-clobber*) echo $$ >/dev/fd/{started}\n'
        "  exec sleep 30;; esac\n",
    )
    run = subprocess.Popen(
        ["bash", str(mac.root / "scripts" / "nightly.sh")],
        env=mac.env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(started,),
    )
    os.close(started)
    copier = None
    try:
        # The copy writes its pid once it runs; EOF means the run ended without one.
        assert select.select([read], [], [], 15)[0]
        copier = int(os.read(read, 64))
        run.send_signal(signal.SIGTERM)
        run.wait(timeout=15)
        # stop_copier waits for the copy, so it is gone before the run exits.
        with pytest.raises(ProcessLookupError):
            os.kill(copier, 0)
    finally:
        os.close(read)
        run.kill()
        if copier is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(copier, signal.SIGKILL)


def test_a_second_run_leaves_the_cas_step_to_the_first(mac: Mac) -> None:
    """PR 703 review: overlapping runs never share the unverified list or a repair."""
    with (mac.root / "ge-cas" / ".ge-backup.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert "another backup run" in done.stdout
    assert not any(call.startswith("gcloud") for call in mac.calls())


def test_a_failed_copy_shows_gclouds_error_in_the_log(mac: Mac) -> None:
    """Pass 1 output feeds the unverified list; on failure its tail reaches the log."""
    _fake(
        mac.root / "bin",
        "gcloud",
        "#!/bin/sh\necho 'ERROR: Reauthentication required.' >&2\nexit 1\n",
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert "Reauthentication required" in done.stderr


def test_a_killed_repairs_temporary_file_is_cleaned_up(mac: Mac) -> None:
    """PR 703 review: a repair download cut short never stays behind in the backup."""
    copy = _bucket(mac, GOOD, GOOD)
    os.utime(copy, (CREATED, CREATED))
    stale = copy.parent / f".{NAME}.k2j4h1"
    stale.write_bytes(b"half a download")

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert not stale.exists() and copy.read_bytes() == GOOD


def test_a_temporary_file_that_cannot_be_removed_fails_the_night(mac: Mac) -> None:
    """PR 703 review: a cleanup that fails is not reported as a good copy."""
    copy = _bucket(mac, GOOD, GOOD)
    os.utime(copy, (CREATED, CREATED))
    locked = copy.parent / "00"
    locked.mkdir()
    (locked / f".{NAME}.k2j4h1").write_bytes(b"half a download")
    locked.chmod(0o500)
    try:
        done = mac.run(mac.root / "scripts" / "nightly.sh")
    finally:
        locked.chmod(0o700)

    assert done.returncode == 1


def test_the_repair_list_never_travels_in_the_environment(mac: Mac) -> None:
    """PR 703 review: a long repair list must not hit macOS's ~1 MiB exec limit."""
    _bucket(mac, GOOD, GOOD[:4])
    real = shutil.which("python3")
    _fake(
        mac.root / "bin",
        "python3",
        f'#!/bin/sh\nenv | grep -c "^GE_CAS_DIFFER=" >>"$FAKE_ROOT/listed-env"\n'
        f'exec {real} "$@"\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    counts = (mac.root / "listed-env").read_text().split()
    assert counts and set(counts) == {"0"}


def test_repairs_stop_when_the_disk_falls_under_the_floor(mac: Mac) -> None:
    """PR 703 review: repair downloads respect the free-space floor too."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    _free(mac, 60)
    copy = _bucket(mac, GOOD, GOOD[:4])
    mac.env["FAKE_DRYRUN_FREE_GIB"] = "40"

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert copy.read_bytes() == GOOD[:4]
    assert "free" in done.stdout + done.stderr


@pytest.mark.parametrize("listed_bytes", [2**30, 2**30 + 1])
def test_repair_must_fit_above_the_floor(mac: Mac, listed_bytes: int) -> None:
    """One GiB of headroom permits exactly one GiB, never one byte more."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    mac.env.update(GE_BACKUP_MIN_FREE_GB="50", FAKE_LISTED_BYTES=str(listed_bytes))
    _free(mac, 51)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    fits = listed_bytes == 2**30
    assert done.returncode == (0 if fits else 1), done.stdout + done.stderr
    assert any("storage cp" in line for line in mac.calls()) == fits
    assert copy.read_bytes() == (GOOD if fits else GOOD[:4])


@pytest.mark.parametrize("local", [GOOD, GOOD[:4]])
@pytest.mark.parametrize("rewrite", ["retained", "removed"])
def test_repair_downloads_the_generation_that_fit(
    mac: Mac, local: bytes, rewrite: str
) -> None:
    """A larger rewrite after listing cannot change the bytes fetched for repair."""
    copy = _bucket(mac, GOOD, local)
    os.utime(copy, (CREATED - 10, CREATED - 10))
    mac.env["FAKE_REWRITE"] = rewrite

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    if rewrite == "retained":
        assert done.returncode == 0, done.stdout + done.stderr
        assert copy.read_bytes() == GOOD
        assert copy.stat().st_mtime == CREATED
    else:
        assert done.returncode == 1, done.stdout + done.stderr
        assert copy.read_bytes() == local
        assert copy.stat().st_mtime == CREATED - 10
    assert list(copy.parent.iterdir()) == [copy]
    downloads = [line.split()[3] for line in mac.calls() if "storage cp" in line]
    assert downloads == [f"gs://{CAS}/sha256/{NAME[:2]}/{NAME[2:4]}/{NAME}#17"]


def test_final_repair_checks_free_space_before_replacing(mac: Mac) -> None:
    """A fast last download can cross the floor between safety samples."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    mac.env.update(GE_BACKUP_MIN_FREE_GB="50", FAKE_COPY_FREE_GIB="49")
    _free(mac, 51)
    (mac.root / "bash_env").write_text('sleep() { wait "$!"; }\n')

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1, done.stdout
    assert "free" in done.stdout + done.stderr
    assert copy.read_bytes() == GOOD[:4]
    assert list(copy.parent.iterdir()) == [copy]


@pytest.mark.parametrize("stop", ["parent", "low", "unreadable"])
def test_stalled_repair_stops_before_unlock(mac: Mac, stop: str) -> None:
    """Parent TERM and an unsafe disk both stop and reap a stalled repair."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    _free(mac, 51)
    mac.env.update(GE_BACKUP_MIN_FREE_GB="50", FAKE_STALL="1")
    if stop != "parent":
        mac.env["FAKE_COPY_FREE_GIB"] = "49" if stop == "low" else "?"
    run = subprocess.Popen(
        ["bash", str(mac.root / "scripts" / "nightly.sh")],
        env=mac.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    copier = None
    try:
        assert run.stdout is not None
        assert b"database dump ok" in run.stdout.readline()
        copier = int(run.stdout.readline())
        if stop == "parent":
            run.terminate()
        out, err = run.communicate(timeout=SCRIPT_SECONDS)
        assert run.returncode == (143 if stop == "parent" else 1), (out, err)
        with pytest.raises(ProcessLookupError):
            os.kill(copier, 0)
        with (mac.root / "ge-cas" / ".ge-backup.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert copy.read_bytes() == GOOD[:4]
        assert list(copy.parent.iterdir()) == [copy]
    finally:
        if copier is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(copier, signal.SIGKILL)
        run.kill()
        run.communicate()


def test_the_night_after_a_repair_is_quiet(mac: Mac) -> None:
    """The repaired copy carries the object's creation time, as rsync's copies do."""
    copy = _bucket(mac, GOOD, GOOD[:4])
    assert mac.run(mac.root / "scripts" / "nightly.sh").returncode == 0

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert int(copy.stat().st_mtime) == CREATED


def test_a_good_copy_whose_time_drifted_is_restamped_not_reported(mac: Mac) -> None:
    """Same size, verified bytes, another mtime: restamp it and keep the night green."""
    copy = _bucket(mac, GOOD, GOOD)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert copy.read_bytes() == GOOD and int(copy.stat().st_mtime) == CREATED


def test_an_equal_size_cloud_rewrite_is_reported_not_restamped(mac: Mac) -> None:
    """PR 703 review: same length, other bytes in the cloud is a rewrite, not drift."""
    copy = _bucket(mac, b"X" * len(GOOD), GOOD)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert copy.read_bytes() == GOOD and int(copy.stat().st_mtime) != CREATED
    assert "differs from the verified local copy" in done.stdout


def test_cloud_bytes_that_fail_the_name_never_replace_a_local_copy(mac: Mac) -> None:
    """A re-fetch whose bytes do not hash to the object's name is discarded."""
    copy = _bucket(mac, b"wrong bytes entirely", GOOD[:4])

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert copy.read_bytes() == GOOD[:4]
    assert [p.name for p in copy.parent.iterdir()] == [NAME]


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


def test_copied_cas_files_are_readable_only_by_this_user(mac: Mac) -> None:
    """PR 703 review: run data copied from the private CAS stays private."""
    _fake(
        mac.root / "bin",
        "gcloud",
        "#!/usr/bin/env bash\n"
        'case "$*" in *no-clobber*)\n'
        f'  printf run-output >"${{@: -1}}/{RUN_OUTPUT}";; esac\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stderr
    copy = mac.root / "ge-cas" / "sha256" / RUN_OUTPUT
    assert copy.stat().st_mode & 0o077 == 0


def _free(mac: Mac, gib: int | None) -> None:
    """Make `df -Pk` report the GiB in `free-gib`, starting at *gib*; None fails df."""
    if gib is None:
        _fake(mac.root / "bin", "df", "#!/bin/sh\nexit 1\n")
        return
    (mac.root / "free-gib").write_text(str(gib))
    _fake(
        mac.root / "bin",
        "df",
        '#!/bin/sh\ngib=$(cat "$FAKE_ROOT/free-gib")\n'
        "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
        'echo "/dev/disk3s5 999999999 1 $((gib * 1024 * 1024)) 1% /"\n',
    )


def test_a_low_disk_skips_the_cas_copy_and_alerts(mac: Mac) -> None:
    """PR 703 security review: below the floor the CAS copy stops and notifies."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]  # the default floor, 50 GiB
    _free(mac, 40)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    calls = mac.calls()
    assert not any(call.startswith("gcloud") for call in calls)
    assert any(call.startswith("osascript") and "free" in call for call in calls)


def test_free_space_that_cannot_be_read_skips_the_copy(mac: Mac) -> None:
    """PR 703 review: a failed space check never lets the copy start blind."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    _free(mac, None)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not any(call.startswith("gcloud") for call in mac.calls())


def test_a_copy_that_runs_the_disk_low_is_stopped_and_alerts(mac: Mac) -> None:
    """PR 703 review: the floor is watched during the copy, not only before it."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    mac.env["GE_BACKUP_SPACE_CHECK_SECONDS"] = "1"
    _free(mac, 60)
    # The copy itself eats the disk: free space falls to 40 GiB, then it keeps going.
    _fake(
        mac.root / "bin",
        "gcloud",
        '#!/bin/sh\necho "gcloud $*" >>"$FAKE_ROOT/calls"\n'
        'case "$*" in *no-clobber*) echo 40 >"$FAKE_ROOT/free-gib"; sleep 20;; esac\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    notes = [call for call in mac.calls() if call.startswith("osascript")]
    assert notes and "free" in notes[0]


def test_a_tripped_space_check_alerts_even_when_the_copy_exits_cleanly(
    mac: Mac,
) -> None:
    """PR 703 review: a copy that ends as the check trips still fails the night."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    mac.env["GE_BACKUP_SPACE_CHECK_SECONDS"] = "1"
    _free(mac, 60)
    # The copy exits 0 as the stop signal lands, as one ending on its own then would.
    _fake(
        mac.root / "bin",
        "gcloud",
        '#!/bin/sh\necho "gcloud $*" >>"$FAKE_ROOT/calls"\n'
        "case \"$*\" in *no-clobber*) trap 'kill $!; exit 0' TERM\n"
        '  echo 40 >"$FAKE_ROOT/free-gib"; sleep 30 & wait;; esac\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    notes = [call for call in mac.calls() if call.startswith("osascript")]
    assert notes and "free" in notes[0]


def test_enough_disk_copies_as_usual(mac: Mac) -> None:
    """Above the floor the night runs normally."""
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    _free(mac, 60)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr


BATCH = "general-envs-poc-20260824-batch"


def _mirrors(mac: Mac) -> Path:
    """Mirror the batch bucket's jobs/ and skill2env/ into a fresh mirror folder."""
    dest = mac.root / "ge-mirror"  # the fixture creates it
    mac.env["GE_BACKUP_MIRRORS"] = f"{BATCH}/jobs {BATCH}/skill2env"
    mac.env["GE_BACKUP_MIRROR_DEST"] = str(dest)
    return dest


def test_each_mirror_is_copied_as_is_after_the_cas(mac: Mac) -> None:
    """jobs/ changes while a run lives, so newer cloud files replace local ones."""
    dest = _mirrors(mac)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    rsyncs = [c for c in mac.calls() if c.startswith("gcloud storage rsync")]
    assert rsyncs[-2:] == [
        f"gcloud storage rsync --recursive gs://{BATCH}/jobs {dest}/{BATCH}/jobs",
        f"gcloud storage rsync --recursive gs://{BATCH}/skill2env "
        f"{dest}/{BATCH}/skill2env",
    ]
    assert (dest / BATCH / "jobs").stat().st_mode & 0o777 == 0o700


def test_a_changed_run_file_replaces_its_older_mirror_copy(mac: Mac) -> None:
    """Review: a live run's trials.json changes after its backup; the newer one wins."""
    dest = _mirrors(mac)
    _bucket(mac, GOOD, GOOD)
    run = Path(BATCH) / "jobs" / "job-1" / "agent" / "live" / "trials.json"
    (mac.root / "mirror-src" / run).parent.mkdir(parents=True)
    (mac.root / "mirror-src" / run).write_text('{"trials": 3, "done": true}')
    (dest / run).parent.mkdir(parents=True)
    (dest / run).write_text('{"trials": 1}')

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    assert (dest / run).read_text() == '{"trials": 3, "done": true}'


# gcloud's line, copied from a production rerun, for a file a running job replaced.
LIVE_FILE_GONE = (
    f"ERROR: gs://{BATCH}/jobs%2Fjob-1%2Fagent%2Flive%2Fharbor.log.tail"
    "#1793962107042153 not found: 404."
)


def test_a_failed_mirror_fails_the_night_and_notifies(mac: Mac) -> None:
    """A mirror that cannot copy is named in the alert."""
    _mirrors(mac)
    _fake(
        mac.root / "bin",
        "gcloud",
        '#!/bin/sh\necho "gcloud $*" >>"$FAKE_ROOT/calls"\n'
        'case "$*" in *batch/jobs*) exit 1;; esac\n',
    )

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    notes = [c for c in mac.calls() if c.startswith("osascript")]
    assert notes and f"mirror {BATCH}/jobs" in notes[0]


# gcloud's line for an error that must fail the night, such as a lost permission.
DENIED = (
    "ERROR: (gcloud.storage.rsync) HTTPError 403: operator@example.com does not have "
    "storage.objects.list access to the Google Cloud Storage bucket."
)


def _failing_jobs_mirror(mac: Mac, *errors: str, then: str = "exit 1") -> None:
    """Fake gcloud whose jobs/ rsync prints *errors*, each after progress dots with no
    newline as gcloud writes them, then 30 copies, then runs *then*."""
    lines = "".join(f"printf '....' >&2; echo '{e}' >&2\n" for e in errors)
    copies = "".join(
        f"echo 'Copying gs://{BATCH}/jobs/job-{n}/manifest.json' >&2\n"
        for n in range(30)
    )
    _fake(
        mac.root / "bin",
        "gcloud",
        f'#!/bin/sh\necho "gcloud $*" >>"$FAKE_ROOT/calls"\n'
        f'case "$*" in *batch/jobs*) {lines}{copies}{then};; esac\n',
    )


def test_a_mirror_error_line_reaches_the_log(mac: Mac) -> None:
    """gcloud prints a file's error mid-run, before more copies; the log shows it."""
    _mirrors(mac)
    _failing_jobs_mirror(mac, DENIED)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert DENIED in done.stderr


def test_a_live_file_replaced_mid_copy_does_not_fail_the_night(mac: Mac) -> None:
    """A running job replaced a listed file; a newer one exists, so the night passes."""
    _mirrors(mac)
    _failing_jobs_mirror(mac, LIVE_FILE_GONE)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 0, done.stdout + done.stderr
    jobs = [
        c for c in mac.calls() if c.startswith("gcloud storage rsync") and "/jobs" in c
    ]
    assert len(jobs) == 1
    assert not [c for c in mac.calls() if c.startswith("osascript")]
    assert "1 files were replaced or removed after the listing" in done.stdout


def test_a_replaced_live_file_does_not_hide_another_error(mac: Mac) -> None:
    """A replaced file's 404 beside any other error still fails the night and alerts."""
    _mirrors(mac)
    _failing_jobs_mirror(mac, LIVE_FILE_GONE, DENIED)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    notes = [c for c in mac.calls() if c.startswith("osascript")]
    assert notes and f"mirror {BATCH}/jobs" in notes[0]


def test_a_copy_killed_after_a_live_file_404_still_fails(mac: Mac) -> None:
    """A gcloud killed by a signal did not finish, whatever 404s it printed first."""
    _mirrors(mac)
    _failing_jobs_mirror(mac, LIVE_FILE_GONE, then="kill -9 $$")

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    notes = [c for c in mac.calls() if c.startswith("osascript")]
    assert notes and f"mirror {BATCH}/jobs" in notes[0]


def test_mirrors_respect_the_free_space_floor(mac: Mac) -> None:
    """Below the floor no mirror starts, and the night alerts."""
    _mirrors(mac)
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    _free(mac, 40)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not any("batch/" in c for c in mac.calls() if c.startswith("gcloud"))


def test_a_missing_mirror_folder_is_never_created(mac: Mac) -> None:
    """An unmounted drive's mirror folder is not recreated on the boot disk."""
    unmounted = mac.root / "Volumes" / "Backup4TB" / "ge-mirror"
    mac.env["GE_BACKUP_MIRRORS"] = f"{BATCH}/jobs"
    mac.env["GE_BACKUP_MIRROR_DEST"] = str(unmounted)

    done = mac.run(mac.root / "scripts" / "nightly.sh")

    assert done.returncode == 1
    assert not unmounted.parent.exists()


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


def test_the_agent_keeps_the_free_space_floor_chosen_at_install(mac: Mac) -> None:
    """PR 703 review: launchd does not inherit the install command's environment."""
    mac.env["GE_BACKUP_MIN_FREE_GB"] = "400"
    assert mac.run(INSTALL).returncode == 0
    assert _agent(mac)["EnvironmentVariables"]["GE_BACKUP_MIN_FREE_GB"] == "400"

    # A fresh install without the variable gets the default.
    (Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist").unlink()
    del mac.env["GE_BACKUP_MIN_FREE_GB"]
    assert mac.run(INSTALL).returncode == 0
    assert _agent(mac)["EnvironmentVariables"]["GE_BACKUP_MIN_FREE_GB"] == "50"


@pytest.mark.parametrize("blank", ["   ", "\t", " \t \n"])
def test_a_blank_mirror_list_is_refused_before_installing(mac: Mac, blank: str) -> None:
    """Review: whitespace alone would skip the default and copy no run data at all."""
    mac.env["GE_BACKUP_MIRRORS"] = blank

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRRORS" in done.stderr


@pytest.mark.parametrize("floor", ["50GB", "08", "99999999999999"])
def test_a_mistyped_floor_is_refused_before_installing(mac: Mac, floor: str) -> None:
    """PR 703 review: only a plain decimal floor bash can use reaches the agent."""
    mac.env["GE_BACKUP_MIN_FREE_GB"] = floor

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIN_FREE_GB" in done.stderr
    assert not (Path(mac.env["HOME"]) / "Library/LaunchAgents").exists()


def test_a_reinstall_keeps_the_settings_it_was_installed_with(mac: Mac) -> None:
    """PR 703 review: rerunning the installer never resets an external-drive setup."""
    drive = mac.root / "Volumes" / "Backup4TB"
    (drive / "ge-db").mkdir(parents=True)
    (drive / "ge-cas").mkdir()
    (drive / "ge-mirror").mkdir()
    first = {
        "GE_DB_DUMP_DEST": str(drive / "ge-db"),
        "GE_BACKUP_CAS_DEST": str(drive / "ge-cas"),
        "GE_BACKUP_MIRROR_DEST": str(drive / "ge-mirror"),
        "GE_BACKUP_MIRRORS": f"{BATCH}/jobs",
        "GE_BACKUP_MIN_FREE_GB": "400",
        "GE_BACKUP_HOUR": "6",
    }
    mac.env.update(first)
    assert mac.run(INSTALL).returncode == 0
    for name in first:
        del mac.env[name]

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    agent = _agent(mac)
    assert agent["StartCalendarInterval"] == {"Hour": 6, "Minute": 0}
    for name in (
        "GE_DB_DUMP_DEST",
        "GE_BACKUP_CAS_DEST",
        "GE_BACKUP_MIN_FREE_GB",
        "GE_BACKUP_MIRROR_DEST",
        "GE_BACKUP_MIRRORS",
    ):
        assert agent["EnvironmentVariables"][name] == first[name]
    assert not (Path(mac.env["HOME"]) / "Backups").exists()
    mac.env["GE_BACKUP_HOUR"] = "7"
    assert mac.run(INSTALL).returncode == 0
    assert _agent(mac)["StartCalendarInterval"]["Hour"] == 7


def test_a_reinstall_keeps_database_and_cas_identity(mac: Mac) -> None:
    """Reinstall retains the original source unless the operator overrides it."""
    first = {
        "GE_DB_DUMP_INSTANCE": "custom-project:region:instance",
        "GE_DB_DUMP_USER": "custom-user",
        "GE_DB_DUMP_IMPERSONATE": "custom-account",
        "GE_BACKUP_CAS_BUCKET": "custom-bucket",
    }
    mac.env.update(first)
    assert mac.run(INSTALL).returncode == 0
    for key in first:
        del mac.env[key]
    (mac.root / "calls").unlink()

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    for key, value in first.items():
        assert _agent(mac)["EnvironmentVariables"][key] == value
    assert not any(call.startswith("terraform ") for call in mac.calls())


def test_install_lock_excludes_a_second_writer_through_commit(mac: Mac) -> None:
    """A separate opener can take the installer lock only after the plist commit."""
    lock = Path(mac.env["HOME"]) / "Library/Application Support/ge-backup/install.lock"
    _fake(
        mac.root / "bin",
        "rm",
        """#!/usr/bin/env python3
import fcntl, os, sys
from pathlib import Path
if any(arg.endswith(".plist.initial") for arg in sys.argv):
    lock = Path.home() / "Library/Application Support/ge-backup/install.lock"
    with lock.open("a") as contender:
        try:
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            Path(os.environ["FAKE_ROOT"], "blocked").touch()
os.execv("/bin/rm", sys.argv)
""",
    )
    done = mac.run(INSTALL)
    assert done.returncode == 0, done.stderr
    assert (mac.root / "blocked").exists()
    with lock.open("a") as contender:
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_a_failed_bootstrap_restores_the_previous_agent(mac: Mac) -> None:
    """A rejected replacement restores and reloads the previous plist."""
    assert mac.run(INSTALL).returncode == 0
    previous = _agent(mac)
    mac.env["GE_BACKUP_HOUR"] = "7"
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER
        + 'if [ "$1" = bootstrap ] && [ ! -e "$FAKE_ROOT/rejected" ]; then\n'
        + '  touch "$FAKE_ROOT/rejected"; exit 1\nfi\n',
    )

    done = mac.run(INSTALL)

    assert done.returncode != 0
    assert _agent(mac) == previous
    bootstrap = [line for line in mac.calls() if line.startswith("launchctl bootstrap")]
    assert len(bootstrap) == 3
    assert "restor" in done.stderr.lower()


def test_an_unreadable_installed_agent_stops_the_reinstall(mac: Mac) -> None:
    """PR 703 review: settings that cannot be read never fall back to the defaults."""
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"not a plist")

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "cannot read" in done.stderr
    assert plist.read_bytes() == b"not a plist"
    assert not (Path(mac.env["HOME"]) / "Backups").exists()


def test_a_mistyped_hour_leaves_the_installed_agent_untouched(mac: Mac) -> None:
    """PR 703 review: a bad GE_BACKUP_HOUR is refused before the plist is touched."""
    assert mac.run(INSTALL).returncode == 0
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    before = plist.read_bytes()
    mac.env["GE_BACKUP_HOUR"] = "4am"

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_HOUR" in done.stderr
    assert plist.read_bytes() == before


def test_the_agent_mirrors_the_batch_buckets_jobs_and_skill2env(mac: Mac) -> None:
    """The run data under jobs/ lives only in the batch bucket, so it is mirrored."""
    del mac.env["GE_BACKUP_CAS_DEST"], mac.env["GE_BACKUP_MIRROR_DEST"]
    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    env = _agent(mac)["EnvironmentVariables"]
    assert env["GE_BACKUP_MIRRORS"] == f"{BATCH}/jobs {BATCH}/skill2env"
    mirror = Path(mac.env["HOME"]) / "Backups/ge-mirror"
    assert env["GE_BACKUP_MIRROR_DEST"] == str(mirror)
    assert mirror.is_dir() and mirror.stat().st_mode & 0o777 == 0o700


def test_a_drive_agent_from_before_mirrors_must_name_its_mirror_folder(
    mac: Mac,
) -> None:
    """Review: jobs/ must not quietly land on the boot disk beside a drive backup."""
    drive = mac.root / "Volumes" / "Backup4TB"
    (drive / "ge-db").mkdir(parents=True)
    (drive / "ge-cas").mkdir()
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    old = {
        "GE_DB_DUMP_DEST": str(drive / "ge-db"),
        "GE_BACKUP_CAS_DEST": str(drive / "ge-cas"),
    }
    plist.write_bytes(
        plistlib.dumps(
            {
                "Label": LABEL,
                "EnvironmentVariables": old,
                "StartCalendarInterval": {"Hour": 4, "Minute": 0},
            }
        )
    )
    del mac.env["GE_BACKUP_CAS_DEST"], mac.env["GE_BACKUP_MIRROR_DEST"]

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRROR_DEST" in done.stderr
    assert not (Path(mac.env["HOME"]) / "Backups").exists()


def test_a_newline_separated_mirror_list_survives_a_reinstall(mac: Mac) -> None:
    """Review: saved settings are read line by line, so the list is saved on one."""
    mac.env["GE_BACKUP_MIRRORS"] = f"{BATCH}/jobs\n{BATCH}/skill2env"
    assert mac.run(INSTALL).returncode == 0
    del mac.env["GE_BACKUP_MIRRORS"]

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    saved = _agent(mac)["EnvironmentVariables"]["GE_BACKUP_MIRRORS"]
    assert saved == f"{BATCH}/jobs {BATCH}/skill2env"


def test_a_wildcard_mirror_is_refused_even_when_it_matches_a_folder(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review: `b/*` must not expand to a matching folder and pass as `b/jobs`."""
    (mac.root / "b" / "jobs").mkdir(parents=True)
    monkeypatch.chdir(mac.root)
    mac.env["GE_BACKUP_MIRRORS"] = "b/*"

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRRORS" in done.stderr


@pytest.mark.parametrize("spelling", ["same", "dot", "symlink"])
def test_a_mirror_folder_shared_with_the_cas_is_refused(
    mac: Mac, spelling: str
) -> None:
    """Review: one folder, however it is spelled, would take its lock twice."""
    cas = Path(mac.env["GE_BACKUP_CAS_DEST"])
    link = mac.root / "cas-link"
    link.symlink_to(cas)
    mirror = {"same": str(cas), "dot": f"{cas}/.", "symlink": str(link)}[spelling]
    mac.env["GE_BACKUP_MIRROR_DEST"] = mirror

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRROR_DEST" in done.stderr


def test_a_malformed_mirror_is_refused_before_installing(mac: Mac) -> None:
    """A mirror is bucket/prefix, with no '..' to climb out of the mirror folder."""
    mac.env["GE_BACKUP_MIRRORS"] = f"{BATCH}/../etc"

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRRORS" in done.stderr


def test_installing_creates_the_default_folders(mac: Mac) -> None:
    """The installer creates the default folders, mode 0700."""
    del mac.env["GE_BACKUP_CAS_DEST"], mac.env["GE_BACKUP_MIRROR_DEST"]

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    home = Path(mac.env["HOME"])
    for folder in (home / "Backups/ge-db", home / "Backups/ge-cas"):
        assert folder.is_dir() and folder.stat().st_mode & 0o777 == 0o700


def test_installing_makes_an_existing_default_folder_private(mac: Mac) -> None:
    """PR 703 review: `mkdir -p` keeps an existing mode, so the installer sets it."""
    del mac.env["GE_BACKUP_CAS_DEST"], mac.env["GE_BACKUP_MIRROR_DEST"]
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


def _relative_folders(mac: Mac, names: tuple[str, str, str]) -> Path:
    """Name the three custom folders relative to a working folder, which is returned."""
    work = mac.root / "work"
    work.mkdir()
    for key, name in zip(
        ("GE_DB_DUMP_DEST", "GE_BACKUP_CAS_DEST", "GE_BACKUP_MIRROR_DEST"),
        names,
        strict=True,
    ):
        mac.env[key] = name
    return work


def test_a_relative_custom_folder_is_stored_as_the_absolute_folder(mac: Mac) -> None:
    """launchd starts the agent elsewhere, so a typed `db` must not reach the plist."""
    work = _relative_folders(mac, ("db", "cas", "mirror"))
    for name in ("db", "cas", "mirror"):
        (work / name).mkdir()

    done = mac.run(INSTALL, cwd=work)

    assert done.returncode == 0, done.stderr
    env = _agent(mac)["EnvironmentVariables"]
    assert env["GE_DB_DUMP_DEST"] == str(work / "db")
    assert env["GE_BACKUP_CAS_DEST"] == str(work / "cas")
    assert env["GE_BACKUP_MIRROR_DEST"] == str(work / "mirror")


def test_a_missing_relative_custom_folder_is_noted_and_stored_absolute(
    mac: Mac,
) -> None:
    """An unmounted relative folder is never created, and is named in full."""
    work = _relative_folders(mac, ("gone/ge-db", "gone/ge-cas", "gone/ge-mirror"))

    done = mac.run(INSTALL, cwd=work)

    assert done.returncode == 0, done.stderr
    assert not (work / "gone").exists()
    assert f"note: {work / 'gone' / 'ge-db'} does not exist now" in done.stderr
    env = _agent(mac)["EnvironmentVariables"]
    assert env["GE_DB_DUMP_DEST"] == str(work / "gone" / "ge-db")


def test_a_symlinked_custom_folder_is_kept_as_typed(mac: Mac) -> None:
    """A link to a removable drive stays a link, so repointing it moves the backup."""
    (mac.root / "drive").mkdir()
    link = mac.root / "drive-link"
    link.symlink_to(mac.root / "drive")
    mac.env["GE_DB_DUMP_DEST"] = str(link)

    done = mac.run(INSTALL)

    assert done.returncode == 0, done.stderr
    assert _agent(mac)["EnvironmentVariables"]["GE_DB_DUMP_DEST"] == str(link)


def test_a_relative_mirror_sharing_the_cas_is_still_refused(mac: Mac) -> None:
    """Guard: anchoring must not hide that one folder is typed twice."""
    work = _relative_folders(mac, ("db", "cas", "cas/."))
    for name in ("db", "cas"):
        (work / name).mkdir()

    done = mac.run(INSTALL, cwd=work)

    assert done.returncode == 2
    assert "GE_BACKUP_MIRROR_DEST" in done.stderr


def test_a_missing_python_is_named_before_any_folder_check(mac: Mac) -> None:
    """Review: without python3 the folder check must not misreport a shared folder."""
    # Every system tool but python*; /bin stays off PATH (merged-/usr: it is
    # /usr/bin, which would bring python3 back).
    tools = mac.root / "system-tools-no-python"
    tools.mkdir()
    for system_dir in ("/usr/bin", "/bin"):
        for name in os.listdir(system_dir):
            source = Path(system_dir) / name
            if (
                not name.startswith("python")
                and source.exists()
                and not (tools / name).exists()
            ):
                (tools / name).symlink_to(source)
    (mac.root / "bin" / "python3").unlink(missing_ok=True)
    mac.env["PATH"] = f"{mac.root / 'bin'}:{tools}"
    assert shutil.which("python3", path=mac.env["PATH"]) is None

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "python3 is not on PATH" in done.stderr


def test_a_missing_tool_refuses_before_installing_anything(mac: Mac) -> None:
    """A tool missing from PATH stops the install before any plist is written."""
    (mac.root / "bin" / "cloud-sql-proxy").unlink()

    done = mac.run(INSTALL)

    assert done.returncode == 2
    assert "cloud-sql-proxy is not on PATH" in done.stderr
    assert not (Path(mac.env["HOME"]) / "Library/LaunchAgents").exists()


@pytest.mark.parametrize("stop", ["bootout", "bootstrap", "rollback", "commit"])
def test_interrupted_reinstall_keeps_the_accepted_agent(mac: Mac, stop: str) -> None:
    """A rejected retry reloads the accepted settings after interruption."""
    mac.env["GE_BACKUP_HOUR"] = "6"
    assert mac.run(INSTALL).returncode == 0
    accepted = _agent(mac)
    mac.env.update(GE_BACKUP_HOUR="7", STOP_AT=stop)
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER
        + """
if [[ "$1" == "$STOP_AT" ]]; then kill -KILL "$PPID"; fi
if [[ "$1" == bootstrap && "$STOP_AT" == rollback ]]; then exit 1; fi
""",
    )
    _fake(
        mac.root / "bin",
        "mv",
        """#!/bin/sh
if [ "$STOP_AT" = rollback ] && [ "$2" = "$3.new" ] && [ -f "$3.previous" ]; then
  kill -KILL "$PPID"
else
  exec /bin/mv "$@"
fi
""",
    )
    _fake(
        mac.root / "bin",
        "rm",
        """#!/bin/sh
if [ "$STOP_AT" = commit ]; then kill -KILL "$PPID"; else exec /bin/rm "$@"; fi
""",
    )
    assert mac.run(INSTALL).returncode == -signal.SIGKILL
    assert _agent(mac)["StartCalendarInterval"]["Hour"] == 7

    del mac.env["GE_BACKUP_HOUR"]
    mac.env["STOP_AT"] = ""
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER
        + """
if [[ "$1" == bootstrap && -f "$3.previous" && ! -f "$FAKE_ROOT/recovered" ]]; then
  cp "$3" "$FAKE_ROOT/recovered"
elif [[ "$1" == bootstrap && ! -f "$FAKE_ROOT/proposal" ]]; then
  cp "$3" "$FAKE_ROOT/proposal"
  exit 1
elif [[ "$1" == bootstrap ]]; then
  cp "$3" "$FAKE_ROOT/reload"
fi
""",
    )
    rejected = mac.run(INSTALL)
    assert rejected.returncode == 1, rejected.stderr
    assert _agent(mac) == accepted
    assert plistlib.loads((mac.root / "recovered").read_bytes()) == accepted
    assert plistlib.loads((mac.root / "proposal").read_bytes()) == accepted
    assert plistlib.loads((mac.root / "reload").read_bytes()) == accepted


def test_failed_rollback_retries_before_new_settings(mac: Mac) -> None:
    """A second bootstrap failure must leave the accepted schedule recoverable."""
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    accepted = plistlib.dumps({"StartCalendarInterval": {"Hour": 6}})
    plist.write_bytes(accepted)
    mac.env["GE_BACKUP_HOUR"] = "7"
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER + 'if [[ "$1" == bootstrap ]]; then exit 1; fi\n',
    )
    rejected = mac.run(INSTALL)
    assert rejected.returncode == 1
    assert "could not reload" in rejected.stderr
    mac.env["GE_BACKUP_HOUR"] = "invalid"
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER + 'if [[ "$1" == bootstrap ]]; then cp "$3" "$FAKE_ROOT/loaded"; fi\n',
    )
    assert mac.run(INSTALL).returncode == 2
    assert (mac.root / "loaded").read_bytes() == accepted
    assert not Path(f"{plist}.previous").exists()


@pytest.mark.parametrize("replacement", [True, False])
def test_interrupted_agent_is_unloaded_before_invalid_retry(
    mac: Mac, replacement: bool
) -> None:
    """A rejected retry cannot leave launchd running an uncommitted schedule."""
    plist = Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    accepted = plistlib.dumps({"StartCalendarInterval": {"Hour": 6}})
    if replacement:
        Path(f"{plist}.previous").write_bytes(accepted)
    else:
        Path(f"{plist}.initial").touch()
    plist.write_bytes(plistlib.dumps({"StartCalendarInterval": {"Hour": 7}}))
    loaded = mac.root / "loaded"
    loaded.write_bytes(plist.read_bytes())
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER
        + """
case "$1" in
    bootout) rm -f "$FAKE_ROOT/loaded";;
    bootstrap) cp "$3" "$FAKE_ROOT/loaded";;
esac
""",
    )
    mac.env["GE_BACKUP_HOUR"] = "invalid"
    assert mac.run(INSTALL).returncode == 2
    if replacement:
        assert loaded.read_bytes() == accepted
    else:
        assert not loaded.exists()


@pytest.mark.parametrize("interrupt", [True, False])
def test_unaccepted_first_install_does_not_supply_defaults(
    mac: Mac, interrupt: bool
) -> None:
    """A first proposal that never loaded cannot supply the next install's hour."""
    mac.env["GE_BACKUP_HOUR"] = "7"
    action = 'kill -KILL "$PPID"' if interrupt else "exit 1"
    _fake(
        mac.root / "bin",
        "launchctl",
        RECORDER + f'if [[ "$1" == bootstrap ]]; then {action}; fi\n',
    )
    assert mac.run(INSTALL).returncode == (-signal.SIGKILL if interrupt else 1)
    if not interrupt:
        assert not (
            Path(mac.env["HOME"]) / "Library/LaunchAgents" / f"{LABEL}.plist"
        ).exists()
    del mac.env["GE_BACKUP_HOUR"]
    _fake(mac.root / "bin", "launchctl")
    assert mac.run(INSTALL).returncode == 0
    assert _agent(mac)["StartCalendarInterval"]["Hour"] == 4


@pytest.mark.parametrize("proxy", [True, False])
def test_installed_dump_binds_only_the_configured_proxy(mac: Mac, proxy: bool) -> None:
    """Probes and dump use the proxy or keep the direct caller's settings."""
    mac.env.update(GE_DB_DUMP_INSTANCE="p:r:i", GE_DB_DUMP_USER="reader")
    assert mac.run(INSTALL).returncode == 0
    mac.env.update(_agent(mac)["EnvironmentVariables"])
    mac.env.update(
        PGHOSTADDR="192.0.2.1",
        PGSERVICE="other",
        PGSERVICEFILE="other.conf",
        PGPORT="6543",
        PGHOST="direct",
        PGUSER="local",
        GE_DB_DUMP_SOCKET_ROOT=".",
    )
    if not proxy:
        del mac.env["GE_DB_DUMP_INSTANCE"]
    # Put a real socket in the allocated proxy directory before the script checks it.
    _fake(
        mac.root / "bin",
        "mktemp",
        """#!/bin/sh
dir=$(/usr/bin/mktemp "$@") || exit 1
case "$dir" in
  */ge-sql.*)
    mkdir "$dir/p:r:i"
    python3 - "$dir/p:r:i/.s.PGSQL.5432" <<'PYTHON'
import socket, sys
socket.socket(socket.AF_UNIX).bind(sys.argv[1])
PYTHON
    ;;
esac
echo "$dir"
""",
    )
    client = """#!/bin/sh
dest="${PGHOSTADDR-}:${PGSERVICE-}:${PGSERVICEFILE-}:${PGPORT-}"
echo "${PGHOST##*/} $PGUSER $PGDATABASE $dest" >>"$FAKE_ROOT/clients"
"""
    _fake(
        mac.root / "bin",
        "psql",
        client + 'case "$*" in *server_version_num*) echo 180000 ;; esac\n',
    )
    _fake(
        mac.root / "bin",
        "pg_dump",
        client + '[ "$1" = --version ] || exit 42\necho "pg_dump (PostgreSQL) 18.7"\n',
    )
    installed = Path(mac.env["HOME"]) / "Library/Application Support/ge-backup/dump.sh"
    done = mac.run(installed, cwd=mac.root)
    assert done.returncode == 42, done.stderr
    expected = (
        "p:r:i reader ge :::"
        if proxy
        else "direct local ge 192.0.2.1:other:other.conf:6543"
    )
    assert (mac.root / "clients").read_text().splitlines() == [expected] * 4
