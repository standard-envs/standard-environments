"""Unique-process launcher for the live Playwright API project."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Protocol

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

REPO_ROOT = Path(__file__).resolve().parents[3]
WEB_ROOT = REPO_ROOT / "web"
HARNESS = Path(__file__).with_name("p1_109_harness.py")
DATABASE_PREFIX = "ge_test_p1_109_b1a"


class LauncherCancelled(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(signal.Signals(signum).name)


class _TokenHex(Protocol):
    def __call__(self, nbytes: int | None = None, /) -> str: ...


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _port(
    environment: Mapping[str, str], name: str, free_port: Callable[[], int]
) -> int:
    raw = environment.get(name)
    if raw is None:
        return free_port()
    try:
        port = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer port") from error
    if not 0 < port < 65536:
        raise ValueError(f"{name} must be between 1 and 65535")
    return port


def _prefer_localhost(url: URL) -> URL:
    """Let local drivers try every loopback address instead of pinning IPv4."""
    return url.set(host="localhost") if url.host == "127.0.0.1" else url


@dataclass(frozen=True)
class PlaywrightInvocation:
    database_url: str
    database_suffix: str
    api_port: int
    proxy_port: int
    next_port: int
    receipt: Path

    def playwright_environment(self) -> dict[str, str]:
        return {
            "GE_P1_109_MANAGED_SERVER": "1",
            "GE_P1_109_API_URL": f"http://127.0.0.1:{self.api_port}",
            "GE_P1_109_PROXY_URL": f"http://127.0.0.1:{self.proxy_port}",
            "GE_P1_109_NEXT_URL": f"http://127.0.0.1:{self.next_port}",
            "GE_P1_109_DATABASE_URL": self.database_url,
            "GE_P1_109_DATABASE_SUFFIX": self.database_suffix,
            "GE_P1_109_API_PORT": str(self.api_port),
            "GE_P1_109_PROXY_PORT": str(self.proxy_port),
            "GE_P1_109_NEXT_PORT": str(self.next_port),
            "GE_P1_109_RECEIPT": str(self.receipt),
            "GE_P1_109_CONTRIBUTOR_ID": "dev-contributor",
            "GE_P1_109_READ_ONLY_ID": "dev-lab",
        }


def build_invocation(
    environment: Mapping[str, str],
    *,
    receipt_root: Path,
    free_port: Callable[[], int] = _free_port,
    token_hex: _TokenHex = secrets.token_hex,
) -> PlaywrightInvocation:
    raw_url = environment.get(
        "GE_API_TEST_DATABASE_URL",
        f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{DATABASE_PREFIX}",
    )
    url = make_url(raw_url)
    if url.drivername not in {"postgresql+asyncpg", "postgresql+psycopg"}:
        raise ValueError("the live Playwright launcher requires PostgreSQL")
    if url.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("the live Playwright launcher requires local PostgreSQL")
    if not (url.database or "").startswith("ge_test_"):
        raise ValueError("the live Playwright launcher requires a test database URL")
    url = _prefer_localhost(url)
    worker_suffix = environment.get("GE_TEST_WORKER_SUFFIX", "")
    if re.fullmatch(r"(?:_gw\d+)?", worker_suffix) is None:
        raise ValueError(f"unsafe test worker suffix: {worker_suffix!r}")

    token = token_hex(6)
    if re.fullmatch(r"[0-9a-f]{12}", token) is None:
        raise ValueError(
            "the live Playwright token must be twelve lowercase hex digits"
        )
    suffix = f"_pw_{token}"
    database_url = url.set(
        database=f"{DATABASE_PREFIX}{worker_suffix}{suffix}"
    ).render_as_string(hide_password=False)
    ports = (
        _port(environment, "GE_P1_109_API_PORT", free_port),
        _port(environment, "GE_P1_109_PROXY_PORT", free_port),
        _port(environment, "GE_P1_109_NEXT_PORT", free_port),
    )
    if len(set(ports)) != 3:
        raise ValueError("live Playwright ports must be distinct")
    return PlaywrightInvocation(
        database_url=database_url,
        database_suffix=suffix,
        api_port=ports[0],
        proxy_port=ports[1],
        next_port=ports[2],
        receipt=receipt_root / f"ge-p1-109-{token}.json",
    )


def _wait_until_running(
    process: subprocess.Popen[bytes], receipt: Path, *, timeout: float
) -> None:
    deadline = time.monotonic() + timeout
    last_state = "receipt absent"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"live harness exited with {process.returncode}")
        if receipt.exists():
            try:
                payload = json.loads(receipt.read_text())
                last_state = str(payload.get("state"))
                if last_state == "running":
                    return
            except json.JSONDecodeError:
                last_state = "receipt being written"
        time.sleep(0.1)
    raise RuntimeError(f"live harness did not become ready: {last_state}")


def _group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_process_group(process: subprocess.Popen[bytes], *, timeout: float) -> None:
    if process.poll() is not None:
        return
    process_group = process.pid
    with suppress(ProcessLookupError):
        os.killpg(process_group, signal.SIGTERM)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(process_group, signal.SIGKILL)
        process.wait(timeout=5)


def _read_receipt(receipt: Path) -> dict[str, object]:
    if not receipt.exists():
        return {}
    try:
        value = json.loads(receipt.read_text())
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _cleanup_recorded_resources(invocation: PlaywrightInvocation) -> None:
    payload = _read_receipt(invocation.receipt)
    recorded = payload.get("recorded_process_groups", [])
    process_groups = (
        [group for group in recorded if isinstance(group, int)]
        if isinstance(recorded, list)
        else []
    )
    for process_group in process_groups:
        if process_group == os.getpgrp():
            raise RuntimeError("refusing to terminate the launcher's process group")
        with suppress(ProcessLookupError):
            os.killpg(process_group, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while (
        any(_group_exists(group) for group in process_groups)
        and time.monotonic() < deadline
    ):
        time.sleep(0.05)
    for process_group in process_groups:
        if _group_exists(process_group):
            with suppress(ProcessLookupError):
                os.killpg(process_group, signal.SIGKILL)

    storage_value = payload.get("storage_root")
    if isinstance(storage_value, str):
        storage_root = Path(storage_value).resolve()
        temporary_root = Path(tempfile.gettempdir()).resolve()
        if not storage_root.is_relative_to(
            temporary_root
        ) or not storage_root.name.startswith("ge-p1-109-b1a"):
            raise RuntimeError(
                f"refusing to remove unsafe storage root: {storage_root}"
            )
        if storage_root.exists():
            shutil.rmtree(storage_root)

    next_build_value = payload.get("next_build_root")
    if isinstance(next_build_value, str):
        next_build_root = Path(next_build_value).resolve()
        if (
            next_build_root.parent != WEB_ROOT.resolve()
            or not next_build_root.name.startswith(".next-ge-p1-109-b1a")
        ):
            raise RuntimeError(
                f"refusing to remove unsafe Next build root: {next_build_root}"
            )
        if next_build_root.exists():
            shutil.rmtree(next_build_root)

    url = make_url(invocation.database_url)
    database = url.database
    expected_database = rf"{DATABASE_PREFIX}(?:_gw\d+)?{invocation.database_suffix}"
    if database is None or re.fullmatch(expected_database, database) is None:
        raise RuntimeError(f"refusing to drop unexpected database: {database!r}")
    admin_url = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (database,),
        )
        connection.execute(
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database))
        )

    if payload:
        payload.update(
            {
                "state": "cleaned",
                "database_dropped": True,
                "storage_removed": True,
                "next_build_removed": True,
            }
        )
        invocation.receipt.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n"
        )


def _stop_harness(
    process: subprocess.Popen[bytes], invocation: PlaywrightInvocation
) -> None:
    if process.poll() is None:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _stop_process_group(process, timeout=0)
    if _read_receipt(invocation.receipt).get("state") != "cleaned":
        _cleanup_recorded_resources(invocation)


def main(argv: Sequence[str] | None = None) -> int:
    with ExitStack() as stack:
        configured_root = os.environ.get("GE_P1_109_RECEIPT_ROOT")
        if configured_root is None:
            raw_root = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="ge-p1-109-playwright-")
            )
        else:
            receipt_root = Path(configured_root)
            receipt_root.mkdir(parents=True, exist_ok=True)
            raw_root = str(receipt_root)
        invocation = build_invocation(os.environ, receipt_root=Path(raw_root))
        harness_environment = os.environ.copy()
        harness_environment["GE_P1_109_DATABASE_SUFFIX"] = invocation.database_suffix
        command = (
            sys.executable,
            str(HARNESS),
            "serve",
            "--database-url",
            invocation.database_url,
            "--api-port",
            str(invocation.api_port),
            "--proxy-port",
            str(invocation.proxy_port),
            "--next-port",
            str(invocation.next_port),
            "--receipt",
            str(invocation.receipt),
        )
        harness: subprocess.Popen[bytes] | None = None
        playwright: subprocess.Popen[bytes] | None = None
        handled_signals = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
        previous_handlers = {
            signum: signal.getsignal(signum) for signum in handled_signals
        }

        def cancel(signum: int, _frame: FrameType | None) -> None:
            raise LauncherCancelled(signum)

        for signum in handled_signals:
            signal.signal(signum, cancel)
        try:
            harness = subprocess.Popen(
                command,
                cwd=REPO_ROOT,
                env=harness_environment,
                start_new_session=True,
            )
            _wait_until_running(harness, invocation.receipt, timeout=300)
            playwright_environment = os.environ.copy()
            playwright_environment.update(invocation.playwright_environment())
            playwright = subprocess.Popen(
                (
                    os.environ.get("GE_P1_109_PNPM", "pnpm"),
                    "exec",
                    "playwright",
                    "test",
                    "--config",
                    "playwright.api.config.ts",
                    *(argv or ()),
                ),
                cwd=WEB_ROOT,
                env=playwright_environment,
                start_new_session=True,
            )
            return playwright.wait()
        except LauncherCancelled as error:
            return 128 + error.signum
        finally:
            for signum in handled_signals:
                signal.signal(signum, signal.SIG_IGN)
            try:
                if playwright is not None:
                    _stop_process_group(playwright, timeout=10)
                if harness is not None:
                    _stop_harness(harness, invocation)
            finally:
                for signum, previous in previous_handlers.items():
                    signal.signal(signum, previous)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
