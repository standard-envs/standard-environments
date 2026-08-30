"""Focused contracts for the isolated Playwright live-gate launcher."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import psycopg
from p1_109_playwright import build_invocation


def test_launcher_builds_unique_coherent_invocations(tmp_path: Path) -> None:
    ports = iter((41001, 41002, 41003, 42001, 42002, 42003))
    tokens = iter(("a1b2c3d4e5f6", "0f1e2d3c4b5a"))
    environment = {
        "GE_API_TEST_DATABASE_URL": (
            "postgresql+asyncpg://ge:ge@127.0.0.1:5432/ge_test_p1_109_b1a"
        )
    }

    first = build_invocation(
        environment,
        receipt_root=tmp_path,
        free_port=lambda: next(ports),
        token_hex=lambda _size: next(tokens),
    )
    second = build_invocation(
        environment,
        receipt_root=tmp_path,
        free_port=lambda: next(ports),
        token_hex=lambda _size: next(tokens),
    )

    assert first.database_url.endswith("/ge_test_p1_109_b1a_pw_a1b2c3d4e5f6")
    assert second.database_url.endswith("/ge_test_p1_109_b1a_pw_0f1e2d3c4b5a")
    assert first.receipt != second.receipt
    assert first.receipt.parent == tmp_path
    assert first.playwright_environment() == {
        "GE_P1_109_MANAGED_SERVER": "1",
        "GE_P1_109_API_URL": "http://127.0.0.1:41001",
        "GE_P1_109_PROXY_URL": "http://127.0.0.1:41002",
        "GE_P1_109_NEXT_URL": "http://127.0.0.1:41003",
        "GE_P1_109_DATABASE_URL": first.database_url,
        "GE_P1_109_DATABASE_SUFFIX": "_pw_a1b2c3d4e5f6",
        "GE_P1_109_API_PORT": "41001",
        "GE_P1_109_PROXY_PORT": "41002",
        "GE_P1_109_NEXT_PORT": "41003",
        "GE_P1_109_RECEIPT": str(first.receipt),
        "GE_P1_109_CONTRIBUTOR_ID": "dev-contributor",
        "GE_P1_109_READ_ONLY_ID": "dev-lab",
    }


def test_launcher_honors_valid_caller_ports_and_rejects_duplicates(
    tmp_path: Path,
) -> None:
    environment = {
        "GE_API_TEST_DATABASE_URL": (
            "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_p1_109_b1a"
        ),
        "GE_P1_109_API_PORT": "51001",
        "GE_P1_109_PROXY_PORT": "51002",
        "GE_P1_109_NEXT_PORT": "51003",
    }
    invocation = build_invocation(
        environment,
        receipt_root=tmp_path,
        token_hex=lambda _size: "123456789abc",
    )

    assert (invocation.api_port, invocation.proxy_port, invocation.next_port) == (
        51001,
        51002,
        51003,
    )

    environment["GE_P1_109_NEXT_PORT"] = "51001"
    try:
        build_invocation(
            environment,
            receipt_root=tmp_path,
            token_hex=lambda _size: "123456789abc",
        )
    except ValueError as error:
        assert str(error) == "live Playwright ports must be distinct"
    else:
        raise AssertionError("duplicate caller-provided ports were accepted")


def test_launcher_keeps_the_xdist_worker_database_namespace(tmp_path: Path) -> None:
    invocation = build_invocation(
        {
            "GE_API_TEST_DATABASE_URL": (
                "postgresql+asyncpg://ge:ge@127.0.0.1:5432/ge_test_anything"
            ),
            "GE_TEST_WORKER_SUFFIX": "_gw9",
        },
        receipt_root=tmp_path,
        token_hex=lambda _size: "abcdef123456",
        free_port=iter((41001, 41002, 41003)).__next__,
    )

    assert invocation.database_url.endswith("/ge_test_p1_109_b1a_gw9_pw_abcdef123456")


def _group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _port_is_closed(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
        connection.settimeout(0.25)
        return connection.connect_ex(("127.0.0.1", port)) != 0


def _database_exists(database: str) -> bool:
    with psycopg.connect(
        "postgresql://ge:ge@127.0.0.1:5432/postgres", autocommit=True
    ) as connection:
        return (
            connection.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
            ).fetchone()
            is not None
        )


def test_terminating_launcher_cleans_the_live_harness(tmp_path: Path) -> None:
    blocking_pnpm = tmp_path / "blocking-pnpm"
    blocking_pnpm.write_text(
        "#!/bin/sh\ntrap 'exit 0' TERM INT HUP\nwhile :; do sleep 1; done\n"
    )
    blocking_pnpm.chmod(0o700)
    receipt_root = tmp_path / "receipts"
    receipt_root.mkdir()
    environment = os.environ.copy()
    environment.update(
        {
            "GE_P1_109_PNPM": str(blocking_pnpm),
            "GE_P1_109_RECEIPT_ROOT": str(receipt_root),
        }
    )
    process = subprocess.Popen(
        (sys.executable, str(Path(__file__).with_name("p1_109_playwright.py"))),
        env=environment,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    receipt: Path | None = None
    running: dict = {}
    deadline = time.monotonic() + 90
    try:
        while time.monotonic() < deadline:
            candidates = list(receipt_root.glob("*.json"))
            if candidates:
                receipt = candidates[0]
                with suppress(json.JSONDecodeError):
                    running = json.loads(receipt.read_text())
                if running.get("state") == "running":
                    break
            if process.poll() is not None:
                raise AssertionError(
                    f"launcher exited before cancellation: {process.returncode}"
                )
            time.sleep(0.05)
        else:
            raise AssertionError(f"launcher never became ready: {running!r}")

        assert receipt is not None
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=40) == 128 + signal.SIGTERM
        cleaned = json.loads(receipt.read_text())
        storage_root = Path(cleaned["storage_root"])

        assert cleaned["state"] == "cleaned"
        assert cleaned["database_dropped"] is True
        assert cleaned["storage_removed"] is True
        assert not storage_root.exists()
        assert not _database_exists(cleaned["database"])
        assert all(
            not _group_exists(group) for group in cleaned["recorded_process_groups"]
        )
        assert all(
            _port_is_closed(cleaned[name])
            for name in ("api_port", "proxy_port", "next_port")
        )
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
