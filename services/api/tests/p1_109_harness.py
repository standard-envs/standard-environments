"""Isolated live HTTP harness for ticket 109 B1a.
It owns one test database, temporary storage root, and its process groups.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy.engine import URL, make_url

_WORKER_SUFFIX = os.environ.get("GE_TEST_WORKER_SUFFIX", "")
if re.fullmatch(r"(?:_gw\d+)?", _WORKER_SUFFIX) is None:
    raise RuntimeError(f"unsafe test worker suffix: {_WORKER_SUFFIX!r}")
_PLAYWRIGHT_SUFFIX = os.environ.get("GE_P1_109_DATABASE_SUFFIX", "")
if re.fullmatch(r"(?:_pw_[0-9a-f]{12})?", _PLAYWRIGHT_SUFFIX) is None:
    raise RuntimeError(f"unsafe Playwright database suffix: {_PLAYWRIGHT_SUFFIX!r}")

DATABASE_PREFIX = "ge_test_p1_109_b1a"
DATABASE_NAME = f"{DATABASE_PREFIX}{_WORKER_SUFFIX}{_PLAYWRIGHT_SUFFIX}"
CONTRIBUTOR = "dev-contributor"
READ_ONLY = "dev-lab"
BENCHMARK_TASK_ID = "10900000-0000-4000-8000-000000000001"
CONTRIBUTOR_TASK_ID = "10900000-0000-4000-8000-000000000002"
HIDDEN_TASK_ID = "10900000-0000-4000-8000-000000000003"

REPO_ROOT = Path(__file__).resolve().parents[3]
API_ROOT = REPO_ROOT / "services" / "api"
WEB_ROOT = REPO_ROOT / "web"
_TEST_DATABASE_URL = make_url(
    os.environ.get(
        "GE_API_TEST_DATABASE_URL",
        f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{DATABASE_NAME}",
    )
)
if _TEST_DATABASE_URL.host == "127.0.0.1":
    _TEST_DATABASE_URL = _TEST_DATABASE_URL.set(host="localhost")
DEFAULT_DSN = _TEST_DATABASE_URL.set(database=DATABASE_NAME).render_as_string(
    hide_password=False
)
DEFAULT_RECEIPT = (
    Path(tempfile.gettempdir()) / f"ge-p1-109-b1a-harness{_WORKER_SUFFIX}.json"
)

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def validated_database_url(raw: str) -> URL:
    """Accept only the ticket's local, isolated database."""
    url = make_url(raw)
    if url.drivername not in {"postgresql+asyncpg", "postgresql+psycopg"}:
        raise ValueError("the ticket 109 harness requires PostgreSQL")
    if url.database != DATABASE_NAME:
        raise ValueError(
            f"refusing database {url.database!r}; expected {DATABASE_NAME!r}"
        )
    if url.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("the ticket 109 harness requires a local PostgreSQL host")
    return url


def _psycopg_url(url: URL, database: str | None = None) -> str:
    return url.set(
        drivername="postgresql",
        database=database if database is not None else url.database,
    ).render_as_string(hide_password=False)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_json(url: str, *, timeout: float, expected_status: str = "ok") -> dict:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=1) as response:  # noqa: S310 - local harness
                payload = json.load(response)
            if payload.get("status") == expected_status:
                return payload
            last_error = RuntimeError(f"unexpected health payload: {payload!r}")
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"timed out waiting for {url}: {last_error}")


def _wait_http(url: str, *, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=1) as response:  # noqa: S310 - local harness
                if response.status < 500:
                    return
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"timed out waiting for {url}: {last_error}")


@dataclass(frozen=True)
class _CacheEntry:
    status: int
    reason: str
    headers: tuple[tuple[str, str], ...]
    body: bytes
    vary: tuple[str, ...]
    request_values: tuple[str, ...]

    def matches(self, headers: Mapping[str, str]) -> bool:
        lowered = {key.casefold(): value for key, value in headers.items()}
        return self.request_values == tuple(
            lowered.get(name.casefold(), "") for name in self.vary
        )


class SharedCachingProxy:
    """Small RFC-shaped shared HTTP cache in front of the live API."""

    def __init__(self, upstream_port: int, port: int = 0) -> None:
        self._upstream_port = upstream_port
        self._entries: dict[str, list[_CacheEntry]] = {}
        self._lock = threading.Lock()
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                proxy._serve(self)

            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                proxy._passthrough(self, "POST")

            def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                proxy._passthrough(self, "PUT")

            def do_OPTIONS(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                proxy._passthrough(self, "OPTIONS")

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="p1-109-shared-cache",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _serve(self, handler: BaseHTTPRequestHandler) -> None:
        request_headers = {key: value for key, value in handler.headers.items()}
        with self._lock:
            cached = next(
                (
                    entry
                    for entry in self._entries.get(handler.path, [])
                    if entry.matches(request_headers)
                ),
                None,
            )
        if cached is not None:
            self._respond(
                handler,
                cached,
                cache_state="HIT",
                stored_entries=self._stored_entry_count(handler.path),
            )
            return

        connection = http.client.HTTPConnection(
            "127.0.0.1", self._upstream_port, timeout=10
        )
        forwarded = {
            key: value
            for key, value in request_headers.items()
            if key.casefold() not in _HOP_BY_HOP | {"host"}
        }
        try:
            connection.request("GET", handler.path, headers=forwarded)
            upstream = connection.getresponse()
            body = upstream.read()
            headers = tuple(
                (key, value)
                for key, value in upstream.getheaders()
                if key.casefold() not in _HOP_BY_HOP | {"content-length"}
            )
            cache_control = {
                directive.strip().split("=", 1)[0].casefold()
                for key, value in headers
                if key.casefold() == "cache-control"
                for directive in value.split(",")
            }
            vary = tuple(
                name.strip()
                for key, value in headers
                if key.casefold() == "vary"
                for name in value.split(",")
                if name.strip()
            )
            lowered = {key.casefold(): value for key, value in request_headers.items()}
            entry = _CacheEntry(
                status=upstream.status,
                reason=upstream.reason,
                headers=headers,
                body=body,
                vary=vary,
                request_values=tuple(lowered.get(name.casefold(), "") for name in vary),
            )
            cacheable = (
                upstream.status == 200
                and "private" not in cache_control
                and "no-store" not in cache_control
                and "*" not in vary
            )
            if cacheable:
                with self._lock:
                    self._entries.setdefault(handler.path, []).append(entry)
            self._respond(
                handler,
                entry,
                cache_state="MISS",
                stored_entries=self._stored_entry_count(handler.path),
            )
        finally:
            connection.close()

    def _stored_entry_count(self, path: str) -> int:
        with self._lock:
            return len(self._entries.get(path, []))

    def _passthrough(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        length = int(handler.headers.get("content-length", "0"))
        body = handler.rfile.read(length) if length else None
        forwarded = {
            key: value
            for key, value in handler.headers.items()
            if key.casefold() not in _HOP_BY_HOP | {"host", "content-length"}
        }
        connection = http.client.HTTPConnection(
            "127.0.0.1", self._upstream_port, timeout=30
        )
        try:
            connection.request(method, handler.path, body=body, headers=forwarded)
            upstream = connection.getresponse()
            response_body = upstream.read()
            entry = _CacheEntry(
                status=upstream.status,
                reason=upstream.reason,
                headers=tuple(
                    (key, value)
                    for key, value in upstream.getheaders()
                    if key.casefold() not in _HOP_BY_HOP | {"content-length"}
                ),
                body=response_body,
                vary=(),
                request_values=(),
            )
            self._respond(
                handler,
                entry,
                cache_state="MISS",
                stored_entries=self._stored_entry_count(handler.path),
            )
        finally:
            connection.close()

    @staticmethod
    def _respond(
        handler: BaseHTTPRequestHandler,
        entry: _CacheEntry,
        *,
        cache_state: str,
        stored_entries: int,
    ) -> None:
        handler.send_response(entry.status, entry.reason)
        for key, value in entry.headers:
            handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(entry.body)))
        handler.send_header("X-P1-109-Cache", cache_state)
        handler.send_header("X-P1-109-Stored-Entries", str(stored_entries))
        handler.end_headers()
        handler.wfile.write(entry.body)


@dataclass(frozen=True)
class HarnessEndpoints:
    api_url: str
    proxy_url: str
    next_url: str | None
    storage_root: Path
    receipt: Path


class HarnessCancelled(RuntimeError):
    """The supervisor received a shutdown signal during cold startup."""


class P1109Harness:
    def __init__(
        self,
        database_url: str,
        *,
        api_port: int = 0,
        proxy_port: int = 0,
        next_port: int = 0,
        receipt: Path = DEFAULT_RECEIPT,
        startup_barrier: Path | None = None,
    ) -> None:
        self.database_url = validated_database_url(database_url)
        self.api_port = api_port or _free_port()
        self.proxy_port = proxy_port or _free_port()
        self.next_port = next_port or _free_port()
        self.receipt = receipt
        self.startup_barrier = startup_barrier
        self.storage_root = Path(
            tempfile.mkdtemp(prefix=f"ge-p1-109-b1a{_WORKER_SUFFIX}-")
        )
        self.next_build_root = WEB_ROOT / f".next-{self.storage_root.name}"
        self.next_tsconfig = self.next_build_root / "tsconfig.json"
        self.identity_fixtures_path = self.storage_root / "identity-fixtures.json"
        self.identity_fixtures_path.write_text(
            json.dumps(
                [
                    {
                        "user_id": CONTRIBUTOR,
                        "role": "contributor",
                        "display_name": "Harness Contributor",
                    },
                    {
                        "user_id": "dev-reviewer",
                        "role": "contributor",
                        "capabilities": ["can_review"],
                        "display_name": "Harness Reviewer",
                    },
                    {
                        "user_id": READ_ONLY,
                        "role": "lab",
                        "display_name": "Harness Read Only",
                    },
                    {
                        "user_id": "dev-admin",
                        "role": "admin",
                        "display_name": "Harness Admin",
                    },
                ]
            )
            + "\n"
        )
        self._processes: list[subprocess.Popen[bytes]] = []
        self._recorded_process_groups: list[int] = []
        self._proxy: SharedCachingProxy | None = None
        self._database_created = False
        self._started = False
        self._stopped = False
        self._startup_phase = "created"
        self._cancelled_signal: str | None = None

    @property
    def endpoints(self) -> HarnessEndpoints:
        return HarnessEndpoints(
            api_url=f"http://127.0.0.1:{self.api_port}",
            proxy_url=f"http://127.0.0.1:{self.proxy_port}",
            next_url=(f"http://127.0.0.1:{self.next_port}" if self._started else None),
            storage_root=self.storage_root,
            receipt=self.receipt,
        )

    def start(self, *, include_next: bool) -> HarnessEndpoints:
        if self._started:
            raise RuntimeError("harness already started")
        self._startup_phase = "database"
        self._recreate_database()
        self._write_receipt("starting")
        self._startup_phase = "migrations"
        self._migrate()
        self._startup_phase = "seed"
        self._seed()
        (self.storage_root / "lifecycle.canary").write_text("p1-109-b1a\n")
        self._startup_phase = "api"
        self._start_api()
        health = _wait_json(
            f"http://127.0.0.1:{self.api_port}/health/ready", timeout=30
        )
        if health.get("database") != "ok" or health.get("object_storage") != "ok":
            raise RuntimeError(f"harness readiness is degraded: {health!r}")
        self._startup_phase = "proxy"
        self._proxy = SharedCachingProxy(self.api_port, self.proxy_port)
        self._proxy.start()
        _wait_json(f"http://127.0.0.1:{self.proxy_port}/health", timeout=5)
        if include_next:
            self._startup_phase = "build"
            self._write_receipt("starting")
            self._build_and_start_next()
            _wait_http(f"http://127.0.0.1:{self.next_port}/", timeout=60)
        self._started = True
        self._startup_phase = "ready"
        self._write_receipt("running")
        return self.endpoints

    def cancel(self, signum: int) -> None:
        self._cancelled_signal = signal.Signals(signum).name
        self._write_receipt("cancelling")

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        if self._proxy is not None:
            self._proxy.close()
            self._proxy = None
        self._terminate_groups(self._processes)
        self._processes.clear()
        if self.next_build_root.exists():
            shutil.rmtree(self.next_build_root)
        if self.storage_root.exists():
            shutil.rmtree(self.storage_root)
        if self._database_created:
            self._drop_database()
        self._write_receipt("cleaned")

    def _admin_connection(self):
        return psycopg.connect(
            _psycopg_url(self.database_url, "postgres"), autocommit=True
        )

    def _terminate_database_connections(self, connection) -> None:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (DATABASE_NAME,),
        )

    def _recreate_database(self) -> None:
        with self._admin_connection() as connection:
            self._terminate_database_connections(connection)
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(
                    sql.Identifier(DATABASE_NAME)
                )
            )
            connection.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(DATABASE_NAME))
            )
        self._database_created = True

    def _drop_database(self) -> None:
        with self._admin_connection() as connection:
            self._terminate_database_connections(connection)
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(
                    sql.Identifier(DATABASE_NAME)
                )
            )
        self._database_created = False

    def _migrate(self) -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        configured_url = self.database_url.render_as_string(hide_password=False)
        previous_url = os.environ.get("GE_API_DATABASE_URL")
        os.environ["GE_API_DATABASE_URL"] = configured_url
        from ge_api.settings import get_api_settings

        get_api_settings.cache_clear()
        try:
            command.upgrade(config, "head", sql=False, tag=None)
        finally:
            if previous_url is None:
                os.environ.pop("GE_API_DATABASE_URL", None)
            else:
                os.environ["GE_API_DATABASE_URL"] = previous_url
            get_api_settings.cache_clear()

    def _seed(self) -> None:
        from ge_api.services.bundles import harbor_content_digest
        from ge_api.testing import write_bundle
        from ge_core.adapters.local_storage import LocalFileStorage

        contributor_bundle = write_bundle(
            self.storage_root / "seed-contributor-bundle",
            name="harness/contributor-private",
        )
        contributor_digest = harbor_content_digest(contributor_bundle)
        contributor_archive = asyncio.run(
            LocalFileStorage(self.storage_root / "blobs").put_dir_layered(
                contributor_bundle
            )
        ).digest
        users = (
            (CONTRIBUTOR, "contributor", "Harness Contributor"),
            (READ_ONLY, "lab", "Harness Read Only"),
            ("dev-admin", "admin", "Harness Admin"),
            ("dev-reviewer", "contributor", "Harness Reviewer"),
        )
        tasks = (
            (
                BENCHMARK_TASK_ID,
                "benchmark-source",
                f"sha256:{'1' * 64}",
                None,
                CONTRIBUTOR,
                "benchmark_reference",
                "benchmark",
                "2026-08-21T12:00:00+00:00",
            ),
            (
                CONTRIBUTOR_TASK_ID,
                "contributor-private",
                contributor_digest,
                contributor_archive,
                CONTRIBUTOR,
                "contributed",
                "private",
                "2026-08-21T11:00:00+00:00",
            ),
            (
                HIDDEN_TASK_ID,
                "admin-hidden",
                f"sha256:{'3' * 64}",
                None,
                "dev-admin",
                "contributed",
                "private",
                "2026-08-21T10:00:00+00:00",
            ),
        )
        with psycopg.connect(
            _psycopg_url(self.database_url), autocommit=True
        ) as connection:
            for user_id, role, display_name in users:
                connection.execute(
                    "INSERT INTO users (user_id, role, display_name) "
                    "VALUES (%s, %s::role, %s)",
                    (user_id, role, display_name),
                )
            connection.execute(
                "INSERT INTO user_capabilities (user_id, capability) "
                "VALUES ('dev-reviewer', 'can_review'::capability)"
            )
            connection.execute(
                "INSERT INTO contributors (user_id, handle, status) VALUES "
                "(%s, %s, 'active'::contributor_status), "
                "('dev-reviewer', 'dev-reviewer', 'core'::contributor_status)",
                (CONTRIBUTOR, CONTRIBUTOR),
            )
            for (
                task_id,
                name,
                digest,
                archive_digest,
                owner,
                provenance,
                visibility,
                created_at,
            ) in tasks:
                connection.execute(
                    "INSERT INTO tasks "
                    "(task_id, org, name, version, digest, archive_digest, "
                    " state, provenance, "
                    " visibility, contributor_id, title, domain, created_at) "
                    "VALUES (%s, 'harness', %s, 1, %s, %s, 'draft'::review_state, "
                    "%s::task_provenance, %s::task_visibility, %s, %s, "
                    "'ticket-109', %s)",
                    (
                        task_id,
                        name,
                        digest,
                        archive_digest,
                        provenance,
                        visibility,
                        owner,
                        name.replace("-", " ").title(),
                        created_at,
                    ),
                )

    def _base_environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "GE_ENVIRONMENT_NAME": "local",
                "GE_API_DATABASE_URL": self.database_url.render_as_string(
                    hide_password=False
                ),
                "GE_DATA_DIR": str(self.storage_root),
                "GE_STORAGE__BACKEND": "local",
                "GE_STORAGE__ROOT": str(self.storage_root / "blobs"),
                "GE_IDENTITY__BACKEND": "dev_header",
                "GE_IDENTITY__DEV_HEADER": "X-Dev-User",
                "GE_IDENTITY__DEV_DEFAULT_USER_ID": CONTRIBUTOR,
                "GE_IDENTITY__DEV_FIXTURES_PATH": str(self.identity_fixtures_path),
                "GE_RUNNER__ENVIRONMENT": "docker",
                "GE_RUNNER__WORK_DIR": str(self.storage_root / "runs"),
                "GE_QUEUE__BACKEND": "memory",
                "GE_METER__BACKEND": "noop",
                "GE_SECRETS__BACKEND": "file",
                "GE_SECRETS__ROOT": str(self.storage_root / "secrets"),
                "GE_API_CORS_ORIGINS": json.dumps(
                    [f"http://127.0.0.1:{self.next_port}"]
                ),
                "PYTHONUNBUFFERED": "1",
            }
        )
        return environment

    def _spawn(
        self,
        command_line: Sequence[str],
        *,
        cwd: Path,
        environment: Mapping[str, str],
    ) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            list(command_line),
            cwd=cwd,
            env=dict(environment),
            start_new_session=True,
        )
        self._processes.append(process)
        self._recorded_process_groups.append(process.pid)
        self._write_receipt("starting")
        return process

    def _run_checked(
        self,
        command_line: Sequence[str],
        *,
        cwd: Path,
        environment: Mapping[str, str],
    ) -> None:
        process = self._spawn(command_line, cwd=cwd, environment=environment)
        if process.wait() != 0:
            raise subprocess.CalledProcessError(process.returncode, command_line)
        self._processes.remove(process)

    def _start_api(self) -> None:
        self._spawn(
            (
                "uv",
                "run",
                "uvicorn",
                "ge_api.main:app",
                "--app-dir",
                "services/api/src",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.api_port),
            ),
            cwd=REPO_ROOT,
            environment=self._base_environment(),
        )

    def _build_and_start_next(self) -> None:
        self.next_build_root.mkdir()
        self.next_tsconfig.write_text(
            json.dumps({"extends": "../tsconfig.json"}) + "\n"
        )
        environment = self._base_environment()
        environment["NEXT_PUBLIC_GE_API_URL"] = f"http://127.0.0.1:{self.proxy_port}"
        environment["GE_P1_109_NEXT_DIST_DIR"] = str(
            Path(self.next_build_root.name) / "build"
        )
        environment["GE_P1_109_NEXT_TSCONFIG"] = str(
            Path(self.next_build_root.name) / self.next_tsconfig.name
        )
        if self.startup_barrier is not None:
            self._run_checked(
                (
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "hold-build",
                    "--startup-barrier",
                    str(self.startup_barrier),
                ),
                cwd=REPO_ROOT,
                environment=environment,
            )
            raise AssertionError("the cold-build barrier must be interrupted")
        self._run_checked(("pnpm", "build"), cwd=WEB_ROOT, environment=environment)
        self._spawn(
            ("pnpm", "start", "--port", str(self.next_port)),
            cwd=WEB_ROOT,
            environment=environment,
        )

    @staticmethod
    def _group_exists(process_group: int) -> bool:
        try:
            os.killpg(process_group, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @classmethod
    def _wait_for_groups(
        cls,
        processes: Sequence[subprocess.Popen[bytes]],
        process_groups: Sequence[int],
        *,
        timeout: float,
    ) -> list[int]:
        deadline = time.monotonic() + timeout
        remaining = list(process_groups)
        while remaining and time.monotonic() < deadline:
            for process in processes:
                process.poll()
            remaining = [group for group in remaining if cls._group_exists(group)]
            if remaining:
                time.sleep(0.05)
        return remaining

    @classmethod
    def _terminate_groups(cls, processes: Sequence[subprocess.Popen[bytes]]) -> None:
        process_groups = list(dict.fromkeys(process.pid for process in processes))
        for process_group in process_groups:
            with suppress(ProcessLookupError):
                os.killpg(process_group, signal.SIGTERM)
        remaining = cls._wait_for_groups(processes, process_groups, timeout=10)
        for process_group in remaining:
            with suppress(ProcessLookupError):
                os.killpg(process_group, signal.SIGKILL)
        remaining = cls._wait_for_groups(processes, remaining, timeout=5)
        for process in processes:
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=0)
        if remaining:
            raise RuntimeError(
                f"recorded process groups survived cleanup: {remaining!r}"
            )

    def _write_receipt(self, state: str) -> None:
        self.receipt.parent.mkdir(parents=True, exist_ok=True)
        self.receipt.write_text(
            json.dumps(
                {
                    "state": state,
                    "database": DATABASE_NAME,
                    "database_dropped": state == "cleaned"
                    and not self._database_created,
                    "storage_root": str(self.storage_root),
                    "storage_removed": state == "cleaned"
                    and not self.storage_root.exists(),
                    "next_build_root": str(self.next_build_root),
                    "next_build_removed": state == "cleaned"
                    and not self.next_build_root.exists(),
                    "recorded_process_groups": self._recorded_process_groups,
                    "api_port": self.api_port,
                    "proxy_port": self.proxy_port,
                    "next_port": self.next_port,
                    "startup_phase": self._startup_phase,
                    "cancelled_by_signal": self._cancelled_signal,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


@contextmanager
def running_harness(
    database_url: str,
    *,
    include_next: bool = False,
    api_port: int = 0,
    proxy_port: int = 0,
    next_port: int = 0,
    receipt: Path = DEFAULT_RECEIPT,
    startup_barrier: Path | None = None,
) -> Iterator[HarnessEndpoints]:
    harness = P1109Harness(
        database_url,
        api_port=api_port,
        proxy_port=proxy_port,
        next_port=next_port,
        receipt=receipt,
        startup_barrier=startup_barrier,
    )
    try:
        yield harness.start(include_next=include_next)
    finally:
        harness.stop()


def _serve(args: argparse.Namespace) -> int:
    harness = P1109Harness(
        args.database_url,
        api_port=args.api_port,
        proxy_port=args.proxy_port,
        next_port=args.next_port,
        receipt=Path(args.receipt),
        startup_barrier=(
            Path(args.startup_barrier) if args.startup_barrier is not None else None
        ),
    )
    cleaning = False

    def stop(_signum: int | None = None, _frame: FrameType | None = None) -> None:
        if _signum is None or cleaning:
            return
        harness.cancel(_signum)
        raise HarnessCancelled(harness._cancelled_signal or "shutdown signal")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    atexit.register(harness.stop)
    try:
        harness.start(include_next=True)
        while True:
            time.sleep(0.25)
    except HarnessCancelled:
        pass
    finally:
        cleaning = True
        harness.stop()
    return 0


def _hold_build(barrier: Path) -> int:
    barrier.parent.mkdir(parents=True, exist_ok=True)
    barrier.write_text("build blocked before completion\n")
    while True:
        time.sleep(60)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("serve", "hold-build"))
    parser.add_argument(
        "--database-url",
        default=os.environ.get("GE_API_TEST_DATABASE_URL", DEFAULT_DSN),
    )
    parser.add_argument("--api-port", type=int, default=8109)
    parser.add_argument("--proxy-port", type=int, default=9109)
    parser.add_argument("--next-port", type=int, default=3109)
    parser.add_argument("--startup-barrier")
    parser.add_argument(
        "--receipt",
        default=os.environ.get("GE_P1_109_HARNESS_RECEIPT", str(DEFAULT_RECEIPT)),
    )
    args = parser.parse_args(argv)
    if args.command == "hold-build":
        if args.startup_barrier is None:
            parser.error("hold-build requires --startup-barrier")
        return _hold_build(Path(args.startup_barrier))
    return _serve(args)


if __name__ == "__main__":
    raise SystemExit(main())
