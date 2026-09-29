"""restore.sh: a dump restores only into a new local ge_test_* database."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
RESTORE = ROOT / "infra" / "db-dumps" / "restore.sh"

# psql and pg_restore as restore.sh calls them: each logs its arguments.
FAKE = """#!/bin/sh
echo "$(basename "$0") $*" >>"$FAKE_LOG"
case "$*" in *alembic_version*) echo 183b1c2d3e4f ;; esac
"""


@pytest.fixture
def tools(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("psql", "pg_restore"):
        (bin_dir / tool).write_text(FAKE)
        (bin_dir / tool).chmod(0o755)
    (tmp_path / "night.dump").write_bytes(b"PGDMP")
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_LOG": str(tmp_path / "calls"),
    }


def _restore(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(RESTORE), *args], env=env, capture_output=True, text=True
    )


def test_a_dump_restores_into_a_new_ge_test_database(
    tools: dict[str, str], tmp_path: Path
) -> None:
    done = _restore(tools, str(tmp_path / "night.dump"), "ge_test_drill")

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "183b1c2d3e4f"
    calls = (tmp_path / "calls").read_text().splitlines()
    assert "create database ge_test_drill" in calls[0]
    assert calls[1].startswith(
        "pg_restore --dbname=postgresql://ge:ge@localhost:5432/ge_test_drill "
    )


@pytest.mark.parametrize("name", ["ge", "postgres", "ge_test", "ge_test_x; drop"])
def test_anything_but_a_ge_test_database_is_refused(
    tools: dict[str, str], tmp_path: Path, name: str
) -> None:
    done = _restore(tools, str(tmp_path / "night.dump"), name)

    assert done.returncode == 2
    assert "is not a ge_test_* database" in done.stderr
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    "server",
    [
        "postgresql://ge:ge@10.0.0.5:5432",
        "postgresql://ge@db.example.com",
        "postgresql://ge@/?host=/tmp/proxy/general-envs-poc-20260824:us-east1:ge-dev-pg",
    ],
)
def test_only_a_local_server_is_restored_into(
    tools: dict[str, str], tmp_path: Path, server: str
) -> None:
    """#533 review: an inherited server URL must not carry a dump onto a remote host."""
    tools["GE_DB_DUMP_RESTORE_SERVER"] = server

    done = _restore(tools, str(tmp_path / "night.dump"), "ge_test_drill")

    assert done.returncode == 2
    assert "not a local server" in done.stderr
    assert not (tmp_path / "calls").exists()
