"""`start-test-postgres` for root, which starts the cluster, and for a non-root caller such as the eval's
`triage` agent, which only checks that a cluster answers as `ge`; `id`, `psql` and the cluster tools are stubs."""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "images" / "plugin-run" / "start-test-postgres.sh"
SBIN = ("/usr/local/sbin", "/usr/sbin", "/sbin")

#: `psql` and the cluster tools log their calls; `runuser` refuses a non-root caller as the real one does.
#: `pg_ctlcluster start` also records the inodes the data dir and two of its files have at that moment.
STUBS = {
    "id": 'echo "$STUB_UID"',
    "psql": 'echo "psql PGPASSWORD=$PGPASSWORD $*" >>"$STUB_CALLS"; exit "$STUB_PSQL_EXIT"',
    "pg_lsclusters": 'echo "16 main 5432 online postgres $STUB_DATADIR /var/log/pg.log"',
    "pg_createcluster": 'echo "pg_createcluster $*" >>"$STUB_CALLS"',
    "pg_ctlcluster": (
        'echo "pg_ctlcluster $*" >>"$STUB_CALLS"\n'
        '[ "$3" != start ] || ls -di "$STUB_DATADIR" "$STUB_DATADIR/PG_VERSION" "$STUB_DATADIR/base/1/2652"'
        ' >"$STUB_START_INODES"\n'
        '[ "$3" != status ] || exit "$STUB_STATUS_EXIT"'
    ),
    "runuser": (
        '[ "$STUB_UID" = 0 ] || { echo "runuser: may not be used by non-root users" >&2; exit 1; }\n'
        'echo "runuser $*" | tr "\\n" " " >>"$STUB_CALLS"; echo >>"$STUB_CALLS"'
    ),
}

# Review finding shown invalid (STA-318): the root branch is unchanged, and running this on Debian would need a
# change to root's PATH line, which this PR leaves as it was; the principal's Mac gate runs it.
ROOT_STUBS_ONLY = pytest.mark.skipif(
    any((Path(sbin) / "runuser").exists() for sbin in SBIN),
    reason="the script puts sbin ahead of the stubs, so this host's real runuser would run instead of the stub",
)


def data_path(tmp_path: Path) -> Path:
    """Where the stub cluster's data dir lives under `tmp_path`, whether or not it exists."""
    return tmp_path / "pg" / "16" / "main"


def make_data_dir(tmp_path: Path) -> Path:
    """The stub cluster's data dir (mode 0700) holding `PG_VERSION` and `base/1/2652`; made on the first call."""
    data = data_path(tmp_path)
    if not data.exists():
        (data / "base" / "1").mkdir(parents=True)
        for relative in ("PG_VERSION", "base/1/2652"):
            (data / relative).write_text(f"{relative}\n")
            (data / relative).chmod(0o600)
        data.chmod(0o700)
    return data


def snapshot(data: Path) -> dict[str, tuple[int, int, bytes | None]]:
    """Each path under the data dir with its inode, its permission bits and, for a file, its bytes."""
    return {
        str(path.relative_to(data)): (
            path.stat().st_ino,
            stat.S_IMODE(path.stat().st_mode),
            path.read_bytes() if path.is_file() else None,
        )
        for path in [data, *data.rglob("*")]
    }


def write_stubs(bin_dir: Path, stubs: dict[str, str]) -> Path:
    """Write each stub into `bin_dir` as an executable."""
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    return bin_dir


@pytest.fixture(scope="module")
def stub_bin(tmp_path_factory) -> Path:
    """The stubs, written once per module; they read their behavior from the environment."""
    return write_stubs(tmp_path_factory.mktemp("stubs"), STUBS)


@pytest.fixture(scope="module")
def failing_cp_bin(tmp_path_factory) -> Path:
    """A lone `cp` that fails, put ahead of the stubs by the test that shows a failed copy changes nothing."""
    return write_stubs(tmp_path_factory.mktemp("stubs-cp"), {"cp": "exit 1"})


def run_script(tmp_path: Path, *bin_dirs: Path, uid: int, psql_exit: int = 0, status_exit: int = 0):
    """Run the script with the stub directories ahead of the system's tools; return its result and its calls."""
    calls = tmp_path / "calls.log"
    calls.touch()
    env = {
        "PATH": ":".join([*map(str, bin_dirs), "/usr/bin", "/bin"]),
        "STUB_UID": str(uid),
        "STUB_PSQL_EXIT": str(psql_exit),
        "STUB_STATUS_EXIT": str(status_exit),
        "STUB_CALLS": str(calls),
        "STUB_DATADIR": str(data_path(tmp_path)),
        "STUB_START_INODES": str(tmp_path / "start-inodes.txt"),
    }
    done = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return done, calls.read_text().splitlines()


def test_a_non_root_caller_whose_cluster_answers_as_ge_exits_zero(tmp_path, stub_bin):
    """A cluster root already started: `triage` probes as the gate's `ge` login and starts nothing."""
    done, calls = run_script(tmp_path, stub_bin, uid=1000)
    assert done.returncode == 0, done.stderr
    assert "already answers" in done.stdout
    probe = [call for call in calls if call.startswith("psql ")]
    assert len(probe) == 1 and all(
        part in probe[0] for part in ("PGPASSWORD=ge", "-h 127.0.0.1", "-p 5432", "-U ge", "-d postgres")
    )
    assert [call for call in calls if not call.startswith("psql ")] == []


def test_a_non_root_caller_whose_cluster_does_not_answer_is_told_root_must_start_it(tmp_path, stub_bin):
    """With no answering cluster it exits 1 saying root must start it, and attempts no start, create or role step."""
    done, calls = run_script(tmp_path, stub_bin, uid=1000, psql_exit=2, status_exit=3)
    assert done.returncode == 1
    assert "root must start it" in done.stderr
    assert [call for call in calls if not call.startswith("psql ")] == []


@ROOT_STUBS_ONLY
def test_root_still_starts_a_stopped_cluster_and_creates_the_ge_role(tmp_path, stub_bin):
    """Root's path is as before: start the stopped cluster, then create `ge` as `postgres`, with no probe."""
    make_data_dir(tmp_path)
    done, calls = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "start-test-postgres: 16 main up on 5432 with role ge"
    assert [call.split(" -c ")[0] for call in calls] == [
        "pg_ctlcluster 16 main status",
        "pg_ctlcluster 16 main start",
        "runuser -u postgres -- psql -q -v ON_ERROR_STOP=1",
    ]
    assert "CREATE ROLE ge LOGIN SUPERUSER PASSWORD 'ge'" in calls[2]


@ROOT_STUBS_ONLY
def test_a_stopped_clusters_data_dir_is_a_fresh_copy_by_the_time_it_starts(tmp_path, stub_bin):
    """The data dir and two of its files are new inodes when `pg_ctlcluster start` runs,
    so no image file is left for the first read-write open to copy up."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    done, _ = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    rows = [line.split(maxsplit=1) for line in (tmp_path / "start-inodes.txt").read_text().splitlines()]
    at_start = {Path(path).relative_to(data).as_posix(): int(inode) for inode, path in rows}
    assert at_start.keys() == {".", "PG_VERSION", "base/1/2652"}
    assert all(at_start[path] != before[path][0] for path in at_start)


@ROOT_STUBS_ONLY
def test_the_copy_keeps_every_mode_and_byte_and_leaves_no_sibling_behind(tmp_path, stub_bin):
    """Postgres refuses a data dir with modes other than 0700 or 0750, so the copy keeps every mode,
    and no `.tmp` or `.new` sibling stays beside it."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    done, _ = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert {path: row[1:] for path, row in snapshot(data).items()} == {path: row[1:] for path, row in before.items()}
    assert before["."][1] == 0o700
    assert [entry.name for entry in data.parent.iterdir()] == ["main"]


@ROOT_STUBS_ONLY
def test_a_copy_left_by_an_interrupted_run_is_replaced_not_nested(tmp_path, stub_bin):
    """A `main.tmp` an earlier run left must not receive the copy as `main.tmp/main` or leak its files into `main`."""
    data = make_data_dir(tmp_path)
    (data.parent / "main.tmp").mkdir()
    (data.parent / "main.tmp" / "stale").write_text("left over\n")
    done, _ = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in data.iterdir()) == ["PG_VERSION", "base"]
    assert [entry.name for entry in data.parent.iterdir()] == ["main"]


@ROOT_STUBS_ONLY
def test_a_swap_killed_while_removing_the_data_dir_is_finished_by_the_next_run(tmp_path, stub_bin):
    """A run killed while deleting `main` leaves it half deleted beside a whole `main.new`, which the next run keeps."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    shutil.copytree(data, data.parent / "main.new", symlinks=True)
    (data / "base" / "1" / "2652").unlink()
    done, _ = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert {path: row[1:] for path, row in snapshot(data).items()} == {path: row[1:] for path, row in before.items()}
    assert [entry.name for entry in data.parent.iterdir()] == ["main"]


@ROOT_STUBS_ONLY
def test_a_swap_killed_after_removing_the_data_dir_is_finished_by_the_next_run(tmp_path, stub_bin):
    """With `main` gone and the whole copy in `main.new`, the next run renames it into place."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    data.rename(data.parent / "main.new")
    done, _ = run_script(tmp_path, stub_bin, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert {path: row[1:] for path, row in snapshot(data).items()} == {path: row[1:] for path, row in before.items()}
    assert [entry.name for entry in data.parent.iterdir()] == ["main"]


# Review finding shown invalid: removing `main` before the copy fails this test, because `main` is then missing.
@ROOT_STUBS_ONLY
def test_a_failed_copy_leaves_the_data_dir_as_it_was_and_starts_nothing(tmp_path, stub_bin, failing_cp_bin):
    """The swap comes after a complete copy, so a failed copy leaves the original untouched and no start follows."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    done, calls = run_script(tmp_path, failing_cp_bin, stub_bin, uid=0, status_exit=3)
    assert done.returncode != 0
    assert snapshot(data) == before
    assert "pg_ctlcluster 16 main start" not in calls


@ROOT_STUBS_ONLY
def test_a_running_cluster_is_left_alone_with_its_data_dir_untouched(tmp_path, stub_bin):
    """With the cluster up the script starts nothing and copies nothing, so running it again is safe."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    done, calls = run_script(tmp_path, stub_bin, uid=0, status_exit=0)
    assert done.returncode == 0, done.stderr
    assert snapshot(data) == before
    assert "pg_ctlcluster 16 main start" not in calls


def test_a_non_root_caller_leaves_the_data_dir_untouched(tmp_path, stub_bin):
    """Only root starts a cluster, so a non-root probe never rewrites the data dir, even of a stopped cluster."""
    data = make_data_dir(tmp_path)
    before = snapshot(data)
    done, _ = run_script(tmp_path, stub_bin, uid=1000, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert snapshot(data) == before
