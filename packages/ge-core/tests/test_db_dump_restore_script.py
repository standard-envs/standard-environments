"""restore.sh: a dump restores only into a new local ge_test_* database."""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from argparse import Namespace
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[3]
RESTORE = ROOT / "infra" / "db-dumps" / "restore.sh"
GRANT_DB_DUMP = ROOT / "infra" / "control-plane" / "scripts" / "grant_db_dump.sql"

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
    untrusted_idx = next(
        i for i, call in enumerate(calls) if "pg_available_extension_versions" in call
    )
    list_idx = next(
        i
        for i, call in enumerate(calls)
        if call == "pg_restore --list" or call.startswith("pg_restore --list ")
    )
    create_idx = next(
        i for i, call in enumerate(calls) if "create database ge_test_drill" in call
    )
    restore_idx = next(
        i
        for i, call in enumerate(calls)
        if call.startswith(
            "pg_restore --dbname=postgresql://ge:ge@localhost:5432/ge_test_drill "
        )
    )
    head_idx = next(i for i, call in enumerate(calls) if "alembic_version" in call)
    assert untrusted_idx < list_idx < create_idx < restore_idx < head_idx
    untrusted_sql = "\n".join(calls[untrusted_idx:list_idx])
    assert "v.superuser" in untrusted_sql
    assert "NOT v.trusted" in untrusted_sql


def test_restore_pins_archive_across_symlink_rotation(tmp_path: Path) -> None:
    """Rotating the current symlink between --list and restore keeps the same dump."""
    gen1 = tmp_path / "gen1"
    gen2 = tmp_path / "gen2"
    gen1.mkdir()
    gen2.mkdir()
    (gen1 / "ge.dump").write_text("GEN1-ARCHIVE")
    (gen2 / "ge.dump").write_text("GEN2-ARCHIVE")
    current = tmp_path / "current"
    current.symlink_to(gen1)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_psql = f"""#!/bin/sh
case "$*" in
  *"create database"*)
    ln -s "{gen2}" "{tmp_path / "current.new"}"
    python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' \\
      "{tmp_path / "current.new"}" "{current}"
    rm -rf "{gen1}"
    ;;
  *alembic_version*)
    echo 183b1c2d3e4f
    ;;
esac
"""
    fake_restore = """#!/bin/sh
for last; do :; done
if [ -f "$last" ]; then
  payload="$(cat "$last")"
else
  payload="$(cat)"
fi
case "$*" in
  *"--list"*) printf 'list:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
  *) printf 'restore:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
esac
"""
    (bin_dir / "psql").write_text(fake_psql)
    (bin_dir / "psql").chmod(0o755)
    (bin_dir / "pg_restore").write_text(fake_restore)
    (bin_dir / "pg_restore").chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "ARCHIVE_LOG": str(tmp_path / "archives"),
    }
    done = _restore(env, str(current / "ge.dump"), "ge_test_rotate")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "archives").read_text().splitlines() == [
        "list:GEN1-ARCHIVE",
        "restore:GEN1-ARCHIVE",
    ]


def test_restore_pins_archive_without_copying_across_filesystems(
    tmp_path: Path,
) -> None:
    """Pinning across filesystems never copies the archive into ~/.cache."""
    gen1 = tmp_path / "gen1"
    gen2 = tmp_path / "gen2"
    gen1.mkdir()
    gen2.mkdir()
    (gen1 / "ge.dump").write_text("GEN1-EXTERNAL")
    (gen2 / "ge.dump").write_text("GEN2-EXTERNAL")
    current = tmp_path / "current"
    current.symlink_to(gen1)
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Simulate an external backup volume where hard-linking into ~/.cache fails (EXDEV).
    (bin_dir / "ln").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "ln").chmod(0o755)
    (bin_dir / "cp").write_text(
        '#!/bin/sh\necho "restore.sh must not copy dump" >&2\nexit 99\n'
    )
    (bin_dir / "cp").chmod(0o755)
    fake_psql = f"""#!/bin/sh
case "$*" in
  *"create database"*)
    python3 -c '
import os, sys
os.symlink(sys.argv[1], sys.argv[2])
os.replace(sys.argv[2], sys.argv[3])
' "{gen2}" "{tmp_path / "current.new"}" "{current}"
    rm -rf "{gen1}"
    ;;
  *alembic_version*)
    echo 183b1c2d3e4f
    ;;
esac
"""
    fake_restore = """#!/bin/sh
payload="$(cat)"
case "$*" in
  *"--list"*) printf 'list:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
  *) printf 'restore:%s\\n' "$payload" >>"$ARCHIVE_LOG" ;;
esac
"""
    (bin_dir / "psql").write_text(fake_psql)
    (bin_dir / "psql").chmod(0o755)
    (bin_dir / "pg_restore").write_text(fake_restore)
    (bin_dir / "pg_restore").chmod(0o755)

    env = {
        **os.environ,
        "HOME": str(fake_home),
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "ARCHIVE_LOG": str(tmp_path / "archives"),
    }
    done = _restore(env, str(current / "ge.dump"), "ge_test_external")
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "archives").read_text().splitlines() == [
        "list:GEN1-EXTERNAL",
        "restore:GEN1-EXTERNAL",
    ]


def test_restore_refuses_missing_python3_before_creating_database(
    tmp_path: Path,
) -> None:
    """Missing python3 fails upfront before creating the target database."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("awk", "basename", "bash", "mkdir", "mktemp", "rm"):
        resolved = shutil.which(tool)
        assert resolved is not None, f"missing host tool {tool}"
        (bin_dir / tool).symlink_to(resolved)
    for tool in ("psql", "pg_restore"):
        (bin_dir / tool).write_text(FAKE)
        (bin_dir / tool).chmod(0o755)
    dump = tmp_path / "night.dump"
    dump.write_bytes(b"PGDMP")
    env = {
        "HOME": str(tmp_path),
        "PATH": str(bin_dir),
        "FAKE_LOG": str(tmp_path / "calls"),
    }
    done = _restore(env, str(dump), "ge_test_missing_py")
    assert done.returncode == 2
    assert "python3" in done.stderr
    assert not (tmp_path / "calls").exists()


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


@dataclass(frozen=True)
class ExtensionArchive:
    """Connection details and dump path for the temporary extension cluster."""

    dump: Path
    port: int
    stem: str
    password: str


def _pick_port() -> int:
    """Return an ephemeral loopback port currently free to bind."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _port_in_use(log_path: Path) -> bool:
    """True when PostgreSQL failed startup because the chosen port was busy."""
    if not log_path.exists():
        return False
    return "address already in use" in log_path.read_text(errors="replace").lower()


def _start_cluster(
    data: Path,
    root: Path,
    extra_options: str = "",
    pick_port: Callable[[], int] = _pick_port,
) -> int:
    """Start a temporary PostgreSQL cluster, retrying if a chosen port is busy."""
    # PostgreSQL rejects port 0 (range 1..65535), so retry distinct busy ports uncapped.
    log_path = root / "server.log"
    failed_ports: set[int] = set()
    while True:
        port = pick_port()
        log_path.unlink(missing_ok=True)
        opts = f"-h 127.0.0.1 -p {port} -k {root}"
        if extra_options:
            opts = f"{opts} {extra_options}"
        result = subprocess.run(
            ["pg_ctl", "-D", str(data), "-l", str(log_path), "-w", "start", "-o", opts],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return port
        if port not in failed_ports and _port_in_use(log_path):
            failed_ports.add(port)
            continue
        detail = (
            log_path.read_text(errors="replace") if log_path.exists() else result.stderr
        )
        raise subprocess.CalledProcessError(
            result.returncode, result.args, output=result.stdout, stderr=detail
        )


def test_start_cluster_retries_when_selected_port_is_taken() -> None:
    """Cluster startup retries past busy ports without an arbitrary attempt cap."""
    if not all(shutil.which(tool) for tool in ("initdb", "pg_ctl")):
        pytest.skip("needs PostgreSQL server tools")
    cache = Path.home() / ".cache" / "ge-db-restore-tests"
    cache.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="port-retry-", dir=cache) as folder,
        ExitStack() as stack,
    ):
        busy_ports: list[int] = []
        for _ in range(6):
            blocker = stack.enter_context(socket.socket())
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy_ports.append(int(blocker.getsockname()[1]))
        root = Path(folder)
        data = root / "data"
        pwfile = root / "pw"
        pwfile.write_text(secrets.token_urlsafe(12))
        pwfile.chmod(0o600)
        subprocess.run(
            [
                "initdb",
                "-D",
                str(data),
                "-U",
                "postgres",
                "-A",
                "scram-sha-256",
                f"--pwfile={pwfile}",
            ],
            check=True,
            capture_output=True,
        )
        pending = list(busy_ports)

        def pick() -> int:
            """Return the held busy ports first, then fresh ephemeral ports."""
            if pending:
                return pending.pop(0)
            return _pick_port()

        port = _start_cluster(data, root, pick_port=pick)
        try:
            assert port not in busy_ports
        finally:
            subprocess.run(
                ["pg_ctl", "-D", str(data), "-w", "stop", "-m", "fast"],
                check=True,
                capture_output=True,
            )


def test_start_cluster_does_not_retry_non_collision_bind_error() -> None:
    """Persistent bind failures fail immediately instead of retrying other ports."""
    if not all(shutil.which(tool) for tool in ("initdb", "pg_ctl")):
        pytest.skip("needs PostgreSQL server tools")
    cache = Path.home() / ".cache" / "ge-db-restore-tests"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="bind-err-", dir=cache) as folder:
        root = Path(folder)
        data = root / "data"
        pwfile = root / "pw"
        pwfile.write_text(secrets.token_urlsafe(12))
        pwfile.chmod(0o600)
        subprocess.run(
            [
                "initdb",
                "-D",
                str(data),
                "-U",
                "postgres",
                "-A",
                "scram-sha-256",
                f"--pwfile={pwfile}",
            ],
            check=True,
            capture_output=True,
        )
        calls = 0

        def pick() -> int:
            """Return one port and fail if startup retries a persistent bind error."""
            nonlocal calls
            calls += 1
            if calls > 1:
                raise AssertionError("retried after non-collision bind failure")
            return _pick_port()

        with pytest.raises(subprocess.CalledProcessError) as exc_info:
            _start_cluster(
                data,
                root,
                extra_options="-c listen_addresses=192.0.2.1",
                pick_port=pick,
            )
        stderr = (exc_info.value.stderr or "").lower()
        assert "could not bind" in stderr
        assert "address already in use" not in stderr
        assert calls == 1


@pytest.fixture
def extension_archive(tmp_path: Path) -> Iterator[ExtensionArchive]:
    """Build a real archive as the restricted dump user on a passworded cluster."""
    tools = ("initdb", "pg_ctl", "pg_dump", "pg_restore", "psql")
    if not all(shutil.which(tool) for tool in tools):
        pytest.skip("needs PostgreSQL server and client tools")
    cache = Path.home() / ".cache" / "ge-db-restore-tests"
    cache.mkdir(parents=True, exist_ok=True)
    # PostgreSQL truncates identifiers past 63 bytes; this isolated cluster stays <=28.
    stem = "ge_test_restore"
    source = f"{stem}_source"
    dump = tmp_path / "extensions.dump"
    password = secrets.token_urlsafe(18)
    with tempfile.TemporaryDirectory(prefix="cluster-", dir=cache) as folder:
        root = Path(folder)
        data = root / "data"
        ext_root = root / "ext"
        ext_dir = ext_root / "extension"
        ext_dir.mkdir(parents=True)
        (ext_dir / "ge_nonsu.control").write_text(
            "comment = 'non-superuser untrusted test extension'\n"
            "default_version = '1.0'\n"
            "superuser = false\n"
            "trusted = false\n"
        )
        (ext_dir / "ge_nonsu--1.0.sql").write_text(
            "CREATE FUNCTION ge_nonsu_one() RETURNS integer "
            "LANGUAGE sql AS 'SELECT 1';\n"
        )
        pwfile = root / "pw"
        pwfile.write_text(password)
        pwfile.chmod(0o600)
        subprocess.run(
            [
                "initdb",
                "-D",
                str(data),
                "-U",
                "postgres",
                "-A",
                "scram-sha-256",
                f"--pwfile={pwfile}",
            ],
            check=True,
            capture_output=True,
        )
        port = _start_cluster(
            data,
            root,
            extra_options=(
                "-c shared_preload_libraries=pg_stat_statements "
                f"-c 'extension_control_path={ext_root}:$system'"
            ),
        )
        try:
            admin = f"postgresql://postgres:{password}@127.0.0.1:{port}"
            subprocess.run(
                [
                    "psql",
                    f"{admin}/postgres",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    f"CREATE ROLE ge LOGIN CREATEDB NOSUPERUSER PASSWORD '{password}'",
                    "-c",
                    f"CREATE ROLE ge_dump LOGIN NOSUPERUSER PASSWORD '{password}'",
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
                    "CREATE SCHEMA query_stats AUTHORIZATION ge",
                    "-c",
                    "CREATE EXTENSION pg_stat_statements WITH SCHEMA query_stats",
                    "-c",
                    "COMMENT ON EXTENSION pg_stat_statements IS 'statistics'",
                    "-c",
                    "CREATE EXTENSION pg_trgm",
                    "-c",
                    "CREATE EXTENSION ge_nonsu",
                    "-c",
                    "CREATE TABLE sample (value text); "
                    "ALTER TABLE sample OWNER TO ge; "
                    "INSERT INTO sample VALUES ('example'); "
                    "CREATE INDEX sample_trgm ON sample "
                    "USING gin (value gin_trgm_ops); "
                    "CREATE TABLE alembic_version (version_num text); "
                    "ALTER TABLE alembic_version OWNER TO ge; "
                    "INSERT INTO alembic_version VALUES ('test_revision')",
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
                    "-v",
                    f"database_name={source}",
                    "-v",
                    "dump_user=ge_dump",
                    "-v",
                    "migrator_user=ge",
                    "-f",
                    str(GRANT_DB_DUMP),
                ],
                check=True,
                capture_output=True,
            )
            dump_url = f"postgresql://ge_dump:{password}@127.0.0.1:{port}/{source}"
            subprocess.run(
                [
                    "pg_dump",
                    "--format=custom",
                    "--no-owner",
                    "--no-acl",
                    "--no-publications",
                    f"--file={dump}",
                    dump_url,
                ],
                check=True,
                capture_output=True,
            )
            yield ExtensionArchive(dump=dump, port=port, stem=stem, password=password)
        finally:
            subprocess.run(
                ["pg_ctl", "-D", str(data), "-w", "stop", "-m", "fast"],
                check=True,
                capture_output=True,
            )


@pytest.mark.parametrize("user,has_statistics", [("ge", False), ("postgres", True)])
def test_restore_preserves_usable_extensions(
    extension_archive: ExtensionArchive, user: str, has_statistics: bool
) -> None:
    """Keep trusted and non-superuser extensions; skip superuser-only for ge."""
    listing = subprocess.run(
        ["pg_restore", "--list", str(extension_archive.dump)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert " SCHEMA - query_stats " in listing
    assert " EXTENSION - pg_stat_statements " in listing
    assert " COMMENT - EXTENSION pg_stat_statements " in listing
    assert " EXTENSION - pg_trgm " in listing
    assert " EXTENSION - ge_nonsu " in listing
    name = f"{extension_archive.stem}_{user}"
    server = (
        f"postgresql://{user}:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}"
    )
    env = {**os.environ, "GE_DB_DUMP_RESTORE_SERVER": server}
    result = _restore(env, str(extension_archive.dump), name)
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
            "COALESCE((SELECT obj_description(e.oid, 'pg_extension') "
            "FROM pg_extension e WHERE e.extname = 'pg_stat_statements'), ''), "
            "EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'), "
            "EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'ge_nonsu'), "
            "to_regclass('public.sample_trgm') IS NOT NULL, "
            "(SELECT count(*) = 1 FROM sample)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    expected_comment = "statistics" if has_statistics else ""
    assert (
        check.stdout.strip()
        == f"{'t' if has_statistics else 'f'}|{expected_comment}|t|t|t|t"
    )


def test_statement_statistics_install_and_downgrade(
    extension_archive: ExtensionArchive,
) -> None:
    """A loaded library installs into its schema and preserves unrelated objects."""
    name = f"{extension_archive.stem}_migration"
    server = (
        f"postgresql://postgres:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}"
    )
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
    url = (
        f"postgresql+psycopg://postgres:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}/{name}"
    )
    ge_url = (
        f"postgresql+psycopg://ge:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}/{name}"
    )
    api = ROOT / "services/api"
    config = Config(str(api / "alembic.ini"))
    config.set_main_option("script_location", str(api / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    config.cmd_opts = Namespace(x=[f"url={url}"])
    engine = sa.create_engine(url)
    ge_engine = sa.create_engine(ge_url)
    try:
        with ge_engine.connect() as connection:
            assert connection.scalar(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_settings "
                    "WHERE name = 'pg_stat_statements.max' "
                    "AND context = 'postmaster')"
                )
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
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE query_stats.keep_me (id integer)"))
        with pytest.raises(sa.exc.DBAPIError, match="cannot drop schema query_stats"):
            command.downgrade(config, "8a4841b9ac79")
        with engine.connect() as connection:
            assert connection.scalar(
                sa.text("SELECT to_regclass('query_stats.keep_me')")
            )
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == "a42c9d3b761e"
            )
        with engine.begin() as connection:
            connection.execute(sa.text("DROP TABLE query_stats.keep_me"))
        command.downgrade(config, "8a4841b9ac79")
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
    finally:
        ge_engine.dispose()
        engine.dispose()


def test_statement_statistics_preserves_existing_schema_installation(
    extension_archive: ExtensionArchive,
) -> None:
    """Upgrade and downgrade leave pg_stat_statements untouched outside query_stats."""
    name = f"{extension_archive.stem}_preinstalled"
    server = (
        f"postgresql://postgres:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}"
    )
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
    url = (
        f"postgresql+psycopg://postgres:{extension_archive.password}"
        f"@127.0.0.1:{extension_archive.port}/{name}"
    )
    api = ROOT / "services/api"
    config = Config(str(api / "alembic.ini"))
    config.set_main_option("script_location", str(api / "migrations"))
    config.set_main_option("sqlalchemy.url", url)
    config.cmd_opts = Namespace(x=[f"url={url}"])
    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("CREATE EXTENSION pg_stat_statements WITH SCHEMA public")
            )
            before_oid = connection.scalar(
                sa.text(
                    "SELECT oid FROM pg_extension WHERE extname = 'pg_stat_statements'"
                )
            )
        assert before_oid is not None
        command.upgrade(config, "a42c9d3b761e")
        with engine.connect() as connection:
            row = connection.execute(
                sa.text(
                    "SELECT e.oid, n.nspname, "
                    "EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'query_stats') "
                    "FROM pg_extension e "
                    "JOIN pg_namespace n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'pg_stat_statements'"
                )
            ).one()
            assert (row[0], row[1], bool(row[2])) == (before_oid, "public", False)
        command.downgrade(config, "8a4841b9ac79")
        with engine.connect() as connection:
            row = connection.execute(
                sa.text(
                    "SELECT e.oid, n.nspname "
                    "FROM pg_extension e "
                    "JOIN pg_namespace n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'pg_stat_statements'"
                )
            ).one()
            assert (row[0], row[1]) == (before_oid, "public")
            assert (
                connection.scalar(sa.text("SELECT version_num FROM alembic_version"))
                == "8a4841b9ac79"
            )
    finally:
        engine.dispose()
