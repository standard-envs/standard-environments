"""infra/db-dumps/dump.sh and grant_db_dump.sql against a throwaway PostgreSQL cluster
migrated to Alembic head with Cloud SQL's role names, writing a local backup folder."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "infra" / "db-dumps" / "dump.sh"
GRANT = REPO / "infra" / "control-plane" / "scripts" / "grant_db_dump.sql"
MIGRATOR = "ge-dev-migrator@test.iam"
DUMPER = "ge-dev-db-dump@test.iam"
ZERO = "ge-dev-zero@test.iam"
INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
LOCK = ".ge-backup.lock"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("initdb", "pg_ctl", "pg_dump", "psql")),
    reason="needs the PostgreSQL server and client tools",
)


@dataclass
class Cluster:
    """A throwaway PostgreSQL cluster at Alembic head, with Cloud SQL's role names."""

    socket_dir: str
    port: int

    def psql(
        self, database: str, user: str, *args: str
    ) -> subprocess.CompletedProcess[str]:
        """Run psql as *user* on *database* and return the finished process."""
        return subprocess.run(
            [
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-h",
                self.socket_dir,
                "-p",
                str(self.port),
                "-U",
                user,
                "-d",
                database,
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def database(self, name: str) -> str:
        """A fresh copy of the migrated schema, closed to PUBLIC (grant_runtime.sql)."""
        for sql in (
            f'CREATE DATABASE {name} TEMPLATE ge_head OWNER "{MIGRATOR}"',
            f"REVOKE CONNECT ON DATABASE {name} FROM PUBLIC",
        ):
            done = self.psql("postgres", "postgres", "-c", sql)
            assert done.returncode == 0, done.stderr
        return name

    def grant(self, database: str) -> None:
        """Apply grant_db_dump.sql to *database* as the migrator."""
        done = self.psql(
            database,
            MIGRATOR,
            "-v",
            f"database_name={database}",
            "-v",
            f"dump_user={DUMPER}",
            "-v",
            f"migrator_user={MIGRATOR}",
            "-f",
            str(GRANT),
        )
        assert done.returncode == 0, done.stderr


def _free_port() -> int:
    """An unused loopback TCP port for the cluster."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
    """Start the cluster once per module, migrate a template database, stop it after."""
    # Unix socket paths are capped near 104 bytes, so not under pytest's tmp_path.
    root = Path(tempfile.mkdtemp(prefix="gedd", dir="/tmp"))
    data, port = root / "data", _free_port()
    subprocess.run(
        [
            "initdb",
            "-D",
            str(data),
            "-U",
            "postgres",
            "--auth-local=trust",
            "--auth-host=reject",
            "--no-instructions",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "pg_ctl",
            "-D",
            str(data),
            "-o",
            f"-k {root} -h '' -p {port}",
            "-l",
            str(root / "log"),
            "-w",
            "start",
        ],
        check=True,
        capture_output=True,
    )
    try:
        found = Cluster(str(root), port)
        setup = found.psql(
            "postgres",
            "postgres",
            "-c",
            "CREATE ROLE cloudsqlsuperuser NOLOGIN CREATEDB",
            "-c",
            f'CREATE ROLE "{MIGRATOR}" LOGIN IN ROLE cloudsqlsuperuser',
            "-c",
            f'CREATE ROLE "{DUMPER}" LOGIN',
            "-c",
            f'CREATE DATABASE ge_head OWNER "{MIGRATOR}"',
        )
        assert setup.returncode == 0, setup.stderr
        user = MIGRATOR.replace("@", "%40")
        url = f"postgresql+asyncpg://{user}@/ge_head?host={root}&port={port}"
        migrated = subprocess.run(
            [sys.executable, "scripts/migrate.py"],
            cwd=REPO / "services" / "api",
            env={
                **os.environ,
                "GE_MIGRATE_DATABASE_URL": url,
                "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert migrated.returncode == 0, migrated.stdout + migrated.stderr
        yield found
    finally:
        subprocess.run(
            ["pg_ctl", "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(root, ignore_errors=True)


def _table_count(cluster: Cluster, database: str) -> int:
    """How many public tables *database* holds."""
    done = cluster.psql(
        database,
        "postgres",
        "-c",
        "select count(*) from pg_tables where schemaname = 'public'",
    )
    return int(done.stdout)


def _head(cluster: Cluster, database: str) -> str:
    """The Alembic head recorded in *database*."""
    return cluster.psql(
        database, "postgres", "-c", "select version_num from alembic_version"
    ).stdout.strip()


# -- grant_db_dump.sql ---------------------------------------------------------


def _dump_as_dumper(
    cluster: Cluster, database: str, out: Path
) -> subprocess.CompletedProcess[str]:
    """Run pg_dump on *database* as the dump user, writing *out*."""
    return subprocess.run(
        [
            "pg_dump",
            "-h",
            cluster.socket_dir,
            "-p",
            str(cluster.port),
            "-U",
            DUMPER,
            "-d",
            database,
            "--format=custom",
            "--no-owner",
            "--no-acl",
            f"--file={out}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_dump_user_can_dump_only_after_the_grant(
    cluster: Cluster, tmp_path: Path
) -> None:
    """Without grant_db_dump.sql the dump user is refused; with it, pg_dump succeeds."""
    database = cluster.database("grant_before_after")

    before = _dump_as_dumper(cluster, database, tmp_path / "before.dump")
    assert before.returncode != 0
    assert "permission denied" in before.stderr

    cluster.grant(database)
    after = _dump_as_dumper(cluster, database, tmp_path / "after.dump")
    assert after.returncode == 0, after.stderr


def test_the_dump_user_cannot_write(cluster: Cluster) -> None:
    """The grant is read-only: an insert as the dump user is refused."""
    database = cluster.database("grant_read_only")
    cluster.grant(database)

    done = cluster.psql(
        database, DUMPER, "-c", "insert into alembic_version (version_num) values ('x')"
    )
    assert done.returncode != 0
    assert "permission denied" in done.stderr


def test_a_table_the_migrator_adds_later_is_dumpable(
    cluster: Cluster, tmp_path: Path
) -> None:
    """Default privileges cover tables the migrator creates after the grant."""
    database = cluster.database("grant_default_privileges")
    cluster.grant(database)
    added = cluster.psql(
        database, MIGRATOR, "-c", "create table later_table (id bigserial primary key)"
    )
    assert added.returncode == 0, added.stderr

    done = _dump_as_dumper(cluster, database, tmp_path / "later.dump")
    assert done.returncode == 0, done.stderr


# -- dump.sh -------------------------------------------------------------------


def _env(cluster: Cluster, database: str, dest: Path, **extra: str) -> dict[str, str]:
    """The environment dump.sh runs with against *database*, writing into *dest*."""
    return {
        **os.environ,
        "PGHOST": cluster.socket_dir,
        "PGPORT": str(cluster.port),
        "PGUSER": DUMPER,
        "GE_DB_DUMP_DEST": str(dest),
        "GE_DB_DUMP_DATABASE": database,
        "GE_DB_DUMP_MIN_BYTES": "1",
        **extra,
    }


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run dump.sh with *env*."""
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    """The backup folder, with last night's generation published as `current`."""
    folder = tmp_path / "ge-db"
    generation = folder / ".ge-db-dump.lastnight"
    generation.mkdir(parents=True)
    (generation / "ge.dump").write_bytes(b"last night")
    sha = hashlib.sha256(b"last night").hexdigest()
    (generation / "ge.json").write_text(json.dumps({"sha256": sha}))
    (folder / "current").symlink_to(generation.name)
    return folder


def _untouched(dest: Path) -> bool:
    """Whether last night's generation is still the published one, and the only one."""
    return (dest / "current/ge.dump").read_bytes() == b"last night" and sorted(
        p.name for p in dest.iterdir() if p.name != LOCK
    ) == [".ge-db-dump.lastnight", "current"]


def _pair_matches(dest: Path) -> bool:
    """Whether the published manifest describes the published dump."""
    manifest = json.loads((dest / "current/ge.json").read_text())
    dump = (dest / "current/ge.dump").read_bytes()
    return manifest.get("sha256") == hashlib.sha256(dump).hexdigest()


def test_a_night_replaces_the_dump_with_a_restorable_one_and_its_manifest(
    cluster: Cluster, dest: Path
) -> None:
    """A good night publishes a private, restorable dump whose manifest describes it."""
    database = cluster.database("dump_happy")
    cluster.grant(database)
    head = _head(cluster, database)

    done = _run(_env(cluster, database, dest))

    assert done.returncode == 0, done.stderr
    generation = (dest / "current").resolve()
    names = sorted(p.name for p in dest.iterdir() if p.name != LOCK)
    assert names == [generation.name, "current"]
    assert sorted(p.name for p in generation.iterdir()) == ["ge.dump", "ge.json"]
    dump = (dest / "current/ge.dump").read_bytes()
    manifest = json.loads((dest / "current/ge.json").read_text())
    assert manifest["bytes"] == len(dump)
    assert manifest["sha256"] == hashlib.sha256(dump).hexdigest()
    assert manifest["alembic_head"] == head
    assert manifest["table_data_entries"] >= 100
    server = cluster.psql(database, "postgres", "-c", "show server_version_num").stdout
    assert manifest["server_version_num"] == int(server)
    assert (dest / "current/ge.dump").stat().st_mode & 0o777 == 0o600

    restored = cluster.database("dump_restored")
    load = subprocess.run(
        [
            "pg_restore",
            "-h",
            cluster.socket_dir,
            "-p",
            str(cluster.port),
            "-U",
            "postgres",
            "-d",
            restored,
            "--exit-on-error",
            "--no-owner",
            "--no-acl",
            "--clean",
            "--if-exists",
            str(dest / "current/ge.dump"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert load.returncode == 0, load.stderr
    assert _head(cluster, restored) == head
    assert _table_count(cluster, restored) == _table_count(cluster, database)


def test_the_head_is_the_one_inside_the_dump(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """A migration that commits between the head query and pg_dump's snapshot."""
    database = cluster.database("dump_race")
    cluster.grant(database)
    real = shutil.which("pg_dump")
    shim = tmp_path / "bin" / "pg_dump"
    shim.parent.mkdir()
    shim.write_text(
        "#!/usr/bin/env bash\n"
        '[[ " $* " == *" --file="* ]] && '
        f'psql -XAtq -h "$PGHOST" -p "$PGPORT" -U postgres -d "$PGDATABASE" '
        "-c \"update alembic_version set version_num = 'zz_race_head'\"\n"
        f'exec {real} "$@"\n'
    )
    shim.chmod(0o755)
    env = _env(cluster, database, dest)
    env["PATH"] = f"{shim.parent}:{env['PATH']}"

    done = _run(env)

    assert done.returncode == 0, done.stderr
    head = json.loads((dest / "current/ge.json").read_text())["alembic_head"]
    assert head == "zz_race_head"


def test_pg_dump_gives_up_on_a_held_lock_instead_of_waiting_forever(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """PR 703 review: a migration holding a table lock fails the night, not hangs it."""
    database = cluster.database("dump_lock_wait")
    cluster.grant(database)
    real = shutil.which("pg_dump")
    seen = tmp_path / "pg_dump-args"
    shim = tmp_path / "bin" / "pg_dump"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\necho "$*" >>{seen}\nexec {real} "$@"\n')
    shim.chmod(0o755)
    env = _env(cluster, database, dest)
    env["PATH"] = f"{shim.parent}:{env['PATH']}"

    done = _run(env)

    assert done.returncode == 0, done.stderr
    dumping = [line for line in seen.read_text().splitlines() if "--file=" in line]
    assert dumping and "--lock-wait-timeout=" in dumping[0]


def _owned_by_zero(cluster: Cluster, database: str, *schemas: str) -> None:
    """Create *schemas* as zero-cache does in production: its own login, no grant."""
    found = cluster.psql(
        "postgres", "postgres", "-c", f"select 1 from pg_roles where rolname = '{ZERO}'"
    )
    if not found.stdout.strip():
        made = cluster.psql("postgres", "postgres", "-c", f'CREATE ROLE "{ZERO}" LOGIN')
        assert made.returncode == 0, made.stderr
    granted = cluster.psql(
        "postgres",
        "postgres",
        "-c",
        f'GRANT CONNECT, CREATE ON DATABASE {database} TO "{ZERO}"',
    )
    assert granted.returncode == 0, granted.stderr
    for schema in schemas:
        done = cluster.psql(
            database,
            ZERO,
            "-c",
            f'CREATE SCHEMA "{schema}"',
            "-c",
            f'CREATE TABLE "{schema}"."changeLog" (watermark text PRIMARY KEY)',
            "-c",
            f"""INSERT INTO "{schema}"."changeLog" VALUES ('0a')""",
        )
        assert done.returncode == 0, done.stderr
    tables = ", ".join(f'"{schema}"."changeLog"' for schema in schemas)
    published = cluster.psql(
        database,
        ZERO,
        "-c",
        f"CREATE PUBLICATION _ge_display_metadata_0 FOR TABLE {tables}",
    )
    assert published.returncode == 0, published.stderr


def test_schemas_another_role_owns_are_left_out_and_named(
    cluster: Cluster, dest: Path
) -> None:
    """Zero's own schemas, which the dump user cannot read, no longer fail the night."""
    database = cluster.database("dump_other_owner")
    cluster.grant(database)
    _owned_by_zero(cluster, database, "ge_display", "ge_display_0/cdc")

    done = _run(_env(cluster, database, dest))

    assert done.returncode == 0, done.stderr
    manifest = json.loads((dest / "current/ge.json").read_text())
    assert manifest["excluded_schemas"] == ["ge_display", "ge_display_0/cdc"]
    toc = subprocess.run(
        ["pg_restore", "--list", str(dest / "current/ge.dump")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "ge_display" not in toc
    restored = cluster.database("dump_other_owner_restored")
    load = subprocess.run(
        [
            "pg_restore",
            "-h",
            cluster.socket_dir,
            "-p",
            str(cluster.port),
            "-U",
            "postgres",
            "-d",
            restored,
            "--exit-on-error",
            "--no-owner",
            "--no-acl",
            "--clean",
            "--if-exists",
            str(dest / "current/ge.dump"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert load.returncode == 0, load.stderr


def test_a_schema_of_the_apps_own_the_grant_misses_still_fails_the_night(
    cluster: Cluster, dest: Path
) -> None:
    """Only other roles' schemas are skipped; an unreadable app schema still fails."""
    database = cluster.database("dump_ungranted_app_schema")
    cluster.grant(database)
    added = cluster.psql(
        database,
        MIGRATOR,
        "-c",
        "create schema later_schema",
        "-c",
        "create table later_schema.later_table (id bigint)",
    )
    assert added.returncode == 0, added.stderr

    done = _run(_env(cluster, database, dest))

    assert done.returncode != 0
    assert "permission denied" in done.stderr
    assert _untouched(dest)


def test_a_run_killed_while_publishing_leaves_a_matching_pair(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """PR 703 review: the dump and manifest are published together or not at all."""
    database = cluster.database("dump_killed")
    cluster.grant(database)
    shims = tmp_path / "bin"
    shims.mkdir()
    count = tmp_path / "moves"
    # Killed at publishing: a two-file publish's 2nd `mv`, or the pointer swap's `ln`.
    for tool, at in (("mv", 2), ("ln", 1)):
        (shims / tool).write_text(
            "#!/usr/bin/env bash\n"
            f"echo x >>{count}\n"
            f'if [[ $(wc -l <{count}) -ge {at} ]]; then kill -9 "$PPID"; exit 1; fi\n'
            f'exec /bin/{tool} "$@"\n'
        )
        (shims / tool).chmod(0o755)
    env = _env(cluster, database, dest)
    env["PATH"] = f"{shims}:{env['PATH']}"

    done = _run(env)

    assert done.returncode == -9 or done.returncode == 137, done.stderr
    assert _pair_matches(dest)


def test_an_older_generation_left_by_a_crash_is_removed(
    cluster: Cluster, dest: Path
) -> None:
    """After publishing, every other generation in the folder is removed."""
    database = cluster.database("dump_prune")
    cluster.grant(database)
    (dest / ".ge-db-dump.crashed").mkdir()
    (dest / ".ge-db-dump.crashed" / "ge.dump").write_bytes(b"half")

    done = _run(_env(cluster, database, dest))

    assert done.returncode == 0, done.stderr
    assert not (dest / ".ge-db-dump.crashed").exists()
    assert not (dest / ".ge-db-dump.lastnight").exists()
    assert _pair_matches(dest)


def test_a_term_right_after_the_swap_keeps_the_new_generation(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """PR 703 review: `launchctl kickstart -k` can land right after the swap."""
    database = cluster.database("dump_term_after_swap")
    cluster.grant(database)
    real = shutil.which("python3")
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'if [[ "$*" == *os.replace* ]]; then {real} "$@"; kill -TERM "$PPID"\n'
        "exit 0; fi\n"
        f'exec {real} "$@"\n'
    )
    shim.chmod(0o755)
    env = _env(cluster, database, dest)
    env["PATH"] = f"{shim.parent}:{env['PATH']}"

    _run(env)

    assert (dest / "current").resolve().name != ".ge-db-dump.lastnight"
    assert _pair_matches(dest)


def test_a_second_run_refuses_while_one_holds_the_folder(
    cluster: Cluster, dest: Path
) -> None:
    """PR 703 review: an on-demand run never prunes a scheduled run's generation."""
    database = cluster.database("dump_locked")
    cluster.grant(database)

    with (dest / LOCK).open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = _run(_env(cluster, database, dest))

    assert done.returncode == 1
    assert "another backup run" in done.stderr
    assert _untouched(dest)


def test_a_dump_under_the_table_floor_keeps_last_nights(
    cluster: Cluster, dest: Path
) -> None:
    """Too few tables fails the night and leaves last night's pair published."""
    database = cluster.database("dump_table_floor")
    cluster.grant(database)
    tables = _table_count(cluster, database)

    done = _run(_env(cluster, database, dest, GE_DB_DUMP_MIN_TABLES=str(tables + 1)))

    assert done.returncode == 1
    assert f"under the floor of {tables + 1}" in done.stderr
    assert _untouched(dest)


def test_a_dump_under_the_byte_floor_keeps_last_nights(
    cluster: Cluster, dest: Path
) -> None:
    """A dump under the byte floor fails the night and leaves last night's pair."""
    database = cluster.database("dump_byte_floor")
    cluster.grant(database)

    done = _run(_env(cluster, database, dest, GE_DB_DUMP_MIN_BYTES="10000000000"))

    assert done.returncode == 1
    assert "byte floor" in done.stderr
    assert _untouched(dest)


def test_a_client_of_another_major_is_refused(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """A pg_dump whose major differs from the server's is refused before dumping."""
    database = cluster.database("dump_version")
    cluster.grant(database)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "pg_dump").write_text("#!/bin/sh\necho 'pg_dump (PostgreSQL) 17.6'\n")
    (fake / "pg_dump").chmod(0o755)

    done = _run(_env(cluster, database, dest, PATH=f"{fake}:{os.environ['PATH']}"))

    assert done.returncode == 1
    assert "pg_dump 17 does not match server" in done.stderr
    assert _untouched(dest)


def test_a_missing_destination_is_never_created(
    cluster: Cluster, tmp_path: Path
) -> None:
    """A missing folder (an unmounted drive) fails the run and is never created."""
    database = cluster.database("dump_unmounted")
    cluster.grant(database)
    unmounted = tmp_path / "Volumes" / "Backup4TB" / "ge-db"

    done = _run(_env(cluster, database, unmounted))

    assert done.returncode == 1
    assert "is missing" in done.stderr
    assert not unmounted.parent.exists()


def test_it_connects_through_the_proxy_as_the_impersonated_dump_user(
    cluster: Cluster, dest: Path, tmp_path: Path
) -> None:
    """With an instance set, the proxy logs in as the impersonated dump account."""
    database = cluster.database("dump_proxy")
    cluster.grant(database)
    fake = tmp_path / "bin"
    fake.mkdir()
    calls = tmp_path / "proxy-calls"
    # The fake proxy serves the cluster's socket where the real one would put its own.
    (fake / "cloud-sql-proxy").write_text(
        "#!/usr/bin/env bash\n"
        f'echo "$@" > {calls}\n'
        'instance="${@: -1}"\n'
        'mkdir -p "$2/$instance"\n'
        f"ln -s {cluster.socket_dir}/.s.PGSQL.{cluster.port} "
        '"$2/$instance/.s.PGSQL.5432"\n'
        "exec sleep 60\n"
    )
    (fake / "cloud-sql-proxy").chmod(0o755)
    # A short slug folder: libpq refuses socket paths over 103 bytes.
    sockets = Path.home() / ".cache" / "gedd"
    sockets.mkdir(parents=True, exist_ok=True)
    env = _env(
        cluster,
        database,
        dest,
        PATH=f"{fake}:{os.environ['PATH']}",
        GE_DB_DUMP_INSTANCE=INSTANCE,
        GE_DB_DUMP_USER=DUMPER,
        GE_DB_DUMP_IMPERSONATE="ge-dev-db-dump@test.iam.gserviceaccount.com",
        GE_DB_DUMP_SOCKET_ROOT=str(sockets),
    )
    del env["PGHOST"], env["PGUSER"]

    done = _run(env)

    assert done.returncode == 0, done.stderr
    argv = calls.read_text().split()
    assert argv[1].startswith(f"{sockets}/ge-sql.")
    assert not Path(argv[1]).exists()  # dump.sh removes its own socket folder
    assert argv[2:] == [
        "--auto-iam-authn",
        "--impersonate-service-account",
        "ge-dev-db-dump@test.iam.gserviceaccount.com",
        INSTANCE,
    ]
    assert json.loads((dest / "current/ge.json").read_text())["alembic_head"]
