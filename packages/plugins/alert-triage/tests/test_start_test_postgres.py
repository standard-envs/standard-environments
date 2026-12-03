"""`start-test-postgres` for root, which starts the cluster, and for a non-root caller such as the eval's
`triage` agent, which only checks that a cluster answers as `ge`; `id`, `psql` and the cluster tools are stubs."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "images" / "plugin-run" / "start-test-postgres.sh"
SBIN = ("/usr/local/sbin", "/usr/sbin", "/sbin")

#: `psql` and the cluster tools log their calls; `runuser` refuses a non-root caller as the real one does.
STUBS = {
    "id": 'echo "$STUB_UID"',
    "psql": 'echo "psql PGPASSWORD=$PGPASSWORD $*" >>"$STUB_CALLS"; exit "$STUB_PSQL_EXIT"',
    "pg_lsclusters": 'echo "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/pg.log"',
    "pg_createcluster": 'echo "pg_createcluster $*" >>"$STUB_CALLS"',
    "pg_ctlcluster": 'echo "pg_ctlcluster $*" >>"$STUB_CALLS"; [ "$3" != status ] || exit "$STUB_STATUS_EXIT"',
    "runuser": (
        '[ "$STUB_UID" = 0 ] || { echo "runuser: may not be used by non-root users" >&2; exit 1; }\n'
        'echo "runuser $*" | tr "\\n" " " >>"$STUB_CALLS"; echo >>"$STUB_CALLS"'
    ),
}


def run_script(tmp_path: Path, *, uid: int, psql_exit: int = 0, status_exit: int = 0):
    """Run the script with the stubs ahead of the system's tools; return its result and the calls it made."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    calls = tmp_path / "calls.log"
    calls.touch()
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "STUB_UID": str(uid),
        "STUB_PSQL_EXIT": str(psql_exit),
        "STUB_STATUS_EXIT": str(status_exit),
        "STUB_CALLS": str(calls),
    }
    done = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    return done, calls.read_text().splitlines()


def test_a_non_root_caller_whose_cluster_answers_as_ge_exits_zero(tmp_path):
    """A cluster root already started: `triage` probes as the gate's `ge` login and starts nothing."""
    done, calls = run_script(tmp_path, uid=1000)
    assert done.returncode == 0, done.stderr
    assert "already answers" in done.stdout
    probe = [call for call in calls if call.startswith("psql ")]
    assert len(probe) == 1 and all(
        part in probe[0] for part in ("PGPASSWORD=ge", "-h 127.0.0.1", "-p 5432", "-U ge", "-d postgres")
    )
    assert [call for call in calls if not call.startswith("psql ")] == []


def test_a_non_root_caller_whose_cluster_does_not_answer_is_told_root_must_start_it(tmp_path):
    """With no answering cluster it exits 1 saying root must start it, and attempts no start, create or role step."""
    done, calls = run_script(tmp_path, uid=1000, psql_exit=2, status_exit=3)
    assert done.returncode == 1
    assert "root must start it" in done.stderr
    assert [call for call in calls if not call.startswith("psql ")] == []


# Review finding shown invalid (STA-318): the root branch is unchanged, and running this on Debian would need a
# change to root's PATH line, which this PR leaves as it was; the principal's Mac gate runs it.
@pytest.mark.skipif(
    any((Path(sbin) / "runuser").exists() for sbin in SBIN),
    reason="the script puts sbin ahead of the stubs, so this host's real runuser would run instead of the stub",
)
def test_root_still_starts_a_stopped_cluster_and_creates_the_ge_role(tmp_path):
    """Root's path is as before: start the stopped cluster, then create `ge` as `postgres`, with no probe."""
    done, calls = run_script(tmp_path, uid=0, status_exit=3)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "start-test-postgres: 16 main up on 5432 with role ge"
    assert [call.split(" -c ")[0] for call in calls] == [
        "pg_ctlcluster 16 main status",
        "pg_ctlcluster 16 main start",
        "runuser -u postgres -- psql -q -v ON_ERROR_STOP=1",
    ]
    assert "CREATE ROLE ge LOGIN SUPERUSER PASSWORD 'ge'" in calls[2]
