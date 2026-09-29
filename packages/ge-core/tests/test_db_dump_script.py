"""infra/db-dumps/dump.sh and grant_db_dump.sql against a throwaway PostgreSQL cluster
migrated to Alembic head with Cloud SQL's role names, and a fake GCS JSON API."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "infra" / "db-dumps" / "dump.sh"
GRANT = REPO / "infra" / "control-plane" / "scripts" / "grant_db_dump.sql"
BUCKET = "general-envs-poc-20260824-db-dumps"
TOKEN = "ya29.fake-db-dump-token"
MIGRATOR = "ge-dev-migrator@test.iam"
DUMPER = "ge-dev-db-dump@test.iam"
INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("initdb", "pg_ctl", "pg_dump", "psql")),
    reason="needs the PostgreSQL server and client tools",
)


@dataclass
class Cluster:
    socket_dir: str
    port: int

    def psql(
        self, database: str, user: str, *args: str
    ) -> subprocess.CompletedProcess[str]:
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
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def cluster() -> Iterator[Cluster]:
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
    done = cluster.psql(
        database,
        "postgres",
        "-c",
        "select count(*) from pg_tables where schemaname = 'public'",
    )
    return int(done.stdout)


def _head(cluster: Cluster, database: str) -> str:
    return cluster.psql(
        database, "postgres", "-c", "select version_num from alembic_version"
    ).stdout.strip()


# -- grant_db_dump.sql ---------------------------------------------------------


def _dump_as_dumper(
    cluster: Cluster, database: str, out: Path
) -> subprocess.CompletedProcess[str]:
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
    database = cluster.database("grant_before_after")

    before = _dump_as_dumper(cluster, database, tmp_path / "before.dump")
    assert before.returncode != 0
    assert "permission denied" in before.stderr

    cluster.grant(database)
    after = _dump_as_dumper(cluster, database, tmp_path / "after.dump")
    assert after.returncode == 0, after.stderr


def test_the_dump_user_cannot_write(cluster: Cluster) -> None:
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
    database = cluster.database("grant_default_privileges")
    cluster.grant(database)
    added = cluster.psql(
        database, MIGRATOR, "-c", "create table later_table (id bigserial primary key)"
    )
    assert added.returncode == 0, added.stderr

    done = _dump_as_dumper(cluster, database, tmp_path / "later.dump")
    assert done.returncode == 0, done.stderr


# -- dump.sh -------------------------------------------------------------------


@dataclass
class Gcs:
    objects: dict[str, bytes] = field(default_factory=dict)
    corrupt: bool = False
    token_requests: int = 0


def _handler(gcs: Gcs) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def _send(self, status: int, body: object = None) -> None:
            payload = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            if self.path != "/token" or self.headers.get("Metadata-Flavor") != "Google":
                self._send(403)
                return
            gcs.token_requests += 1
            self._send(200, {"access_token": TOKEN, "expires_in": 3599})

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            query = {key: values[0] for key, values in parse_qs(url.query).items()}
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self._send(401)
                return
            if (
                url.path != f"/upload/storage/v1/b/{BUCKET}/o"
                or query.get("uploadType") != "media"
            ):
                self._send(400)
                return
            # objectCreator cannot replace, so only a create-if-absent upload may run.
            if query.get("ifGenerationMatch") != "0":
                self._send(403)
                return
            name = query["name"]
            if name in gcs.objects:
                self._send(412)
                return
            gcs.objects[name] = body
            md5 = hashlib.md5(b"corrupt" if gcs.corrupt else body).digest()
            self._send(
                200,
                {
                    "name": name,
                    "size": str(len(body)),
                    "md5Hash": base64.b64encode(md5).decode(),
                },
            )

    return Handler


@pytest.fixture
def gcs() -> Iterator[tuple[Gcs, str]]:
    state = Gcs()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _env(cluster: Cluster, database: str, api: str, **extra: str) -> dict[str, str]:
    return {
        **os.environ,
        "PGHOST": cluster.socket_dir,
        "PGPORT": str(cluster.port),
        "PGUSER": DUMPER,
        "GE_DB_DUMP_BUCKET": BUCKET,
        "GE_DB_DUMP_DATABASE": database,
        "GE_DB_DUMP_MIN_BYTES": "1",
        "GE_DB_DUMP_STORAGE_API": api,
        "GE_DB_DUMP_TOKEN_URL": f"{api}/token",
        **extra,
    }


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_a_night_uploads_a_restorable_dump_and_its_manifest(
    cluster: Cluster, gcs: tuple[Gcs, str], tmp_path: Path
) -> None:
    state, api = gcs
    database = cluster.database("dump_happy")
    cluster.grant(database)
    head = _head(cluster, database)

    done = _run(_env(cluster, database, api, CLOUD_RUN_EXECUTION="ge-dev-db-dump-abc"))

    assert done.returncode == 0, done.stderr
    dump_name, manifest_name = sorted(state.objects)
    assert dump_name.endswith(f"-{head}.dump") and manifest_name.endswith(
        f"-{head}.json"
    )
    year, month, base = dump_name.split("/")[1:]
    assert dump_name.startswith("ge/") and base.startswith(f"ge-{year}{month}")
    manifest = json.loads(state.objects[manifest_name])
    dump = state.objects[dump_name]
    assert manifest["object"] == dump_name
    assert manifest["bytes"] == len(dump)
    assert manifest["sha256"] == hashlib.sha256(dump).hexdigest()
    assert manifest["alembic_head"] == head
    assert manifest["table_data_entries"] >= 100
    assert manifest["execution"] == "ge-dev-db-dump-abc"
    server = cluster.psql(database, "postgres", "-c", "show server_version_num").stdout
    assert manifest["server_version_num"] == int(server)

    (tmp_path / "night.dump").write_bytes(dump)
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
            str(tmp_path / "night.dump"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert load.returncode == 0, load.stderr
    assert _head(cluster, restored) == head
    assert _table_count(cluster, restored) == _table_count(cluster, database)


def test_the_head_is_the_one_inside_the_dump(
    cluster: Cluster, gcs: tuple[Gcs, str], tmp_path: Path
) -> None:
    """A migration that commits between the head query and pg_dump's snapshot."""
    state, api = gcs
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
    env = _env(cluster, database, api)
    env["PATH"] = f"{shim.parent}:{env['PATH']}"

    done = _run(env)

    assert done.returncode == 0, done.stderr
    dump_name, manifest_name = sorted(state.objects)
    assert dump_name.endswith("-zz_race_head.dump")
    assert json.loads(state.objects[manifest_name])["alembic_head"] == "zz_race_head"


def test_a_dump_under_the_table_floor_uploads_nothing(
    cluster: Cluster, gcs: tuple[Gcs, str]
) -> None:
    state, api = gcs
    database = cluster.database("dump_table_floor")
    cluster.grant(database)
    tables = _table_count(cluster, database)

    done = _run(_env(cluster, database, api, GE_DB_DUMP_MIN_TABLES=str(tables + 1)))

    assert done.returncode == 1
    assert f"under the floor of {tables + 1}" in done.stderr
    assert state.objects == {}


def test_a_dump_under_the_byte_floor_uploads_nothing(
    cluster: Cluster, gcs: tuple[Gcs, str]
) -> None:
    state, api = gcs
    database = cluster.database("dump_byte_floor")
    cluster.grant(database)

    done = _run(_env(cluster, database, api, GE_DB_DUMP_MIN_BYTES="10000000000"))

    assert done.returncode == 1
    assert "byte floor" in done.stderr
    assert state.objects == {}


def test_a_client_of_another_major_is_refused(
    cluster: Cluster, gcs: tuple[Gcs, str], tmp_path: Path
) -> None:
    state, api = gcs
    database = cluster.database("dump_version")
    cluster.grant(database)
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "pg_dump").write_text("#!/bin/sh\necho 'pg_dump (PostgreSQL) 17.6'\n")
    (fake / "pg_dump").chmod(0o755)

    done = _run(_env(cluster, database, api, PATH=f"{fake}:{os.environ['PATH']}"))

    assert done.returncode == 1
    assert "pg_dump 17 does not match server" in done.stderr
    assert state.objects == {}


def test_an_existing_object_is_never_replaced(
    cluster: Cluster, gcs: tuple[Gcs, str], tmp_path: Path
) -> None:
    state, api = gcs
    database = cluster.database("dump_conflict")
    cluster.grant(database)
    fake = tmp_path / "bin"
    fake.mkdir()
    # Two runs in one second would name the same object.
    (fake / "date").write_text("#!/bin/sh\necho 20260929T053000Z\n")
    (fake / "date").chmod(0o755)
    env = _env(cluster, database, api, PATH=f"{fake}:{os.environ['PATH']}")
    assert _run(env).returncode == 0
    first = dict(state.objects)

    again = _run(env)

    assert again.returncode == 1
    assert "answered 412" in again.stderr
    assert state.objects == first


def test_a_stored_object_that_differs_fails_the_night(
    cluster: Cluster, gcs: tuple[Gcs, str]
) -> None:
    state, api = gcs
    state.corrupt = True
    database = cluster.database("dump_corrupt")
    cluster.grant(database)

    done = _run(_env(cluster, database, api))

    assert done.returncode == 1
    assert "different size or md5" in done.stderr


def test_in_the_job_it_connects_through_the_proxy_as_its_iam_user(
    cluster: Cluster, gcs: tuple[Gcs, str], tmp_path: Path
) -> None:
    state, api = gcs
    database = cluster.database("dump_proxy")
    cluster.grant(database)
    fake = tmp_path / "bin"
    fake.mkdir()
    calls = tmp_path / "proxy-calls"
    # The fake proxy serves the cluster's socket where the real one would put its own.
    (fake / "cloud-sql-proxy").write_text(
        "#!/bin/sh\n"
        f'echo "$@" > {calls}\n'
        'mkdir -p "$2/$4"\n'
        f'ln -s {cluster.socket_dir}/.s.PGSQL.{cluster.port} "$2/$4/.s.PGSQL.5432"\n'
        "exec sleep 60\n"
    )
    (fake / "cloud-sql-proxy").chmod(0o755)
    env = _env(
        cluster,
        database,
        api,
        PATH=f"{fake}:{os.environ['PATH']}",
        GE_DB_DUMP_INSTANCE=INSTANCE,
        GE_DB_DUMP_USER=DUMPER,
    )
    del env["PGHOST"], env["PGUSER"]

    done = _run(env)

    assert done.returncode == 0, done.stderr
    assert calls.read_text().split()[2:] == ["--auto-iam-authn", INSTANCE]
    assert len(state.objects) == 2


def test_the_alerts_watch_the_job_terraform_names() -> None:
    """#533 review: the alert queries interpolate the job's name, not restate it."""
    source = (REPO / "infra/control-plane/dev/db_dumps.tf").read_text()
    assert 'job_name=\\"ge-dev-db-dump\\"' not in source
    assert source.count('job_name=\\"${local.db_dump_job_name}\\"') == 2
