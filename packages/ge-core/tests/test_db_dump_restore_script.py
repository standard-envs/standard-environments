"""restore.sh: a dump restores only into a new local ge_test_* database."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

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
    assert any("create database ge_test_drill" in call for call in calls)
    assert any(
        call.startswith(
            "pg_restore --dbname=postgresql://ge:ge@localhost:5432/ge_test_drill "
        )
        for call in calls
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


@pytest.fixture
def extension_archive(tmp_path: Path) -> Iterator[tuple[Path, int, str]]:
    """Build a real archive in an isolated cluster with an unprivileged restore role."""
    tools = ("initdb", "pg_ctl", "pg_dump", "pg_restore", "psql")
    if not all(shutil.which(tool) for tool in tools):
        pytest.skip("needs PostgreSQL server and client tools")
    cache = Path.home() / ".cache" / "ge-db-restore-tests"
    cache.mkdir(parents=True, exist_ok=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    base = urlsplit(os.environ.get("GE_API_TEST_DATABASE_URL", "")).path.lstrip("/")
    base = base if base.startswith("ge_test_") else "ge_test_restore"
    stem = f"{base[:35]}_{uuid4().hex[:8]}"
    source = f"{stem}_source"
    dump = tmp_path / "extensions.dump"
    with tempfile.TemporaryDirectory(prefix="cluster-", dir=cache) as folder:
        root = Path(folder)
        data = root / "data"
        subprocess.run(
            ["initdb", "-D", str(data), "-U", "postgres", "-A", "trust"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "pg_ctl",
                "-D",
                str(data),
                "-l",
                str(root / "server.log"),
                "-w",
                "start",
                "-o",
                f"-h 127.0.0.1 -p {port} -k {root} "
                "-c shared_preload_libraries=pg_stat_statements",
            ],
            check=True,
            capture_output=True,
        )
        try:
            admin = f"postgresql://postgres@127.0.0.1:{port}"
            subprocess.run(
                [
                    "psql",
                    f"{admin}/postgres",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE ROLE ge LOGIN CREATEDB NOSUPERUSER",
                    "-c",
                    f'CREATE DATABASE "{source}" OWNER ge',
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "psql",
                    f"{admin}/{source}",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    "CREATE SCHEMA query_stats; "
                    "CREATE EXTENSION pg_stat_statements WITH SCHEMA query_stats; "
                    "COMMENT ON EXTENSION pg_stat_statements IS 'statistics'; "
                    "CREATE EXTENSION pg_trgm; "
                    "CREATE TABLE sample (value text); "
                    "INSERT INTO sample VALUES ('example'); "
                    "CREATE INDEX sample_trgm ON sample "
                    "USING gin (value gin_trgm_ops); "
                    "CREATE TABLE alembic_version (version_num text); "
                    "INSERT INTO alembic_version VALUES ('test_revision')",
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["pg_dump", "--format=custom", f"--file={dump}", f"{admin}/{source}"],
                check=True,
                capture_output=True,
            )
            yield dump, port, stem
        finally:
            subprocess.run(
                ["pg_ctl", "-D", str(data), "-w", "stop", "-m", "fast"],
                check=True,
                capture_output=True,
            )


@pytest.mark.parametrize("user,has_statistics", [("ge", False), ("postgres", True)])
def test_restore_preserves_usable_extensions(
    extension_archive: tuple[Path, int, str], user: str, has_statistics: bool
) -> None:
    """Keep trusted extensions and skip untrusted ones only for a non-superuser."""
    dump, port, stem = extension_archive
    listing = subprocess.run(
        ["pg_restore", "--list", str(dump)], capture_output=True, text=True, check=True
    ).stdout
    assert " EXTENSION - pg_stat_statements " in listing
    assert " COMMENT - EXTENSION pg_stat_statements " in listing
    assert " EXTENSION - pg_trgm " in listing
    name = f"{stem}_{user}"
    server = f"postgresql://{user}@127.0.0.1:{port}"
    env = {**os.environ, "GE_DB_DUMP_RESTORE_SERVER": server}
    result = _restore(env, str(dump), name)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "test_revision"
    check = subprocess.run(
        [
            "psql",
            f"{server}/{name}",
            "-XAt",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "SELECT EXISTS (SELECT 1 FROM pg_extension "
            "WHERE extname = 'pg_stat_statements'), "
            "EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'), "
            "to_regclass('public.sample_trgm') IS NOT NULL, "
            "(SELECT count(*) = 1 FROM sample)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert check.stdout.strip() == f"{'t' if has_statistics else 'f'}|t|t|t"


def test_statement_statistics_install_and_downgrade(
    extension_archive: tuple[Path, int, str],
) -> None:
    """A loaded library installs into its schema and is removed on downgrade."""
    _, port, stem = extension_archive
    name = f"{stem}_migration"
    server = f"postgresql://postgres@127.0.0.1:{port}"
    subprocess.run(
        [
            "psql",
            f"{server}/postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            f'CREATE DATABASE "{name}"',
        ],
        check=True,
        capture_output=True,
    )
    url = f"postgresql+psycopg://postgres@127.0.0.1:{port}/{name}"
    api = ROOT / "services/api"
    config = Config(str(api / "alembic.ini"))
    config.set_main_option("script_location", str(api / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    config.cmd_opts = Namespace(x=[f"url={url}"])
    engine = sa.create_engine(url)
    try:
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text("SELECT current_setting('pg_stat_statements.track', true)")
                )
                == "top"
            )
        command.upgrade(config, "a42c9d3b761e")
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT n.nspname FROM pg_extension e "
                        "JOIN pg_namespace n ON n.oid = e.extnamespace "
                        "WHERE e.extname = 'pg_stat_statements'"
                    )
                )
                == "query_stats"
            )
        error = None
        try:
            command.downgrade(config, "8a4841b9ac79")
        except sa.exc.DBAPIError as exc:
            error = exc
        with engine.connect() as connection:
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_extension "
                        "WHERE extname = 'pg_stat_statements')"
                    )
                )
                is False
            )
            assert (
                connection.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_namespace "
                        "WHERE nspname = 'query_stats')"
                    )
                )
                is False
            )
        if error is not None:
            raise error
    finally:
        engine.dispose()
