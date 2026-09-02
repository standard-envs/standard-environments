"""Focused contracts for the isolated Playwright live-gate launcher."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO

import psycopg
from p1_109_playwright import (
    DATABASE_PREFIX,
    WEB_ROOT,
    PlaywrightInvocation,
    _cleanup_recorded_resources,
    _prefer_localhost,
    _stop_process_group,
    build_invocation,
)
from psycopg import sql
from sqlalchemy.engine import make_url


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
    assert make_url(first.database_url).host == "localhost"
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
    base_url = os.environ.get(
        "GE_API_TEST_DATABASE_URL",
        f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{DATABASE_PREFIX}",
    )
    admin_url = _prefer_localhost(make_url(base_url)).set(
        drivername="postgresql", database="postgres"
    )
    with psycopg.connect(
        admin_url.render_as_string(hide_password=False), autocommit=True
    ) as connection:
        return (
            connection.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
            ).fetchone()
            is not None
        )


def _invocation_from_receipt(receipt: Path) -> PlaywrightInvocation:
    payload = json.loads(receipt.read_text())
    database = str(payload["database"])
    suffix = database[database.index("_pw_") :]
    base_url = os.environ.get(
        "GE_API_TEST_DATABASE_URL",
        f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{DATABASE_PREFIX}",
    )
    database_url = (
        _prefer_localhost(make_url(base_url))
        .set(database=database)
        .render_as_string(hide_password=False)
    )
    return PlaywrightInvocation(
        database_url=database_url,
        database_suffix=suffix,
        api_port=int(payload["api_port"]),
        proxy_port=int(payload["proxy_port"]),
        next_port=int(payload["next_port"]),
        receipt=receipt,
    )


def _emergency_stop_launcher(
    process: subprocess.Popen[bytes], receipt: Path | None
) -> None:
    _stop_process_group(process, timeout=40)
    if receipt is None or not receipt.exists():
        return
    if json.loads(receipt.read_text()).get("state") != "cleaned":
        _cleanup_recorded_resources(_invocation_from_receipt(receipt))


def test_emergency_launcher_cleanup_removes_the_isolated_next_build(
    tmp_path: Path,
) -> None:
    invocation = build_invocation(os.environ, receipt_root=tmp_path)
    database = make_url(invocation.database_url).database
    assert database is not None
    admin_url = make_url(invocation.database_url).set(
        drivername="postgresql", database="postgres"
    )
    with psycopg.connect(
        admin_url.render_as_string(hide_password=False), autocommit=True
    ) as connection:
        connection.execute(
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database))
        )
    storage_root = Path(tempfile.mkdtemp(prefix="ge-p1-109-b1a-fallback-"))
    next_build_root = (
        WEB_ROOT / f".next-ge-p1-109-b1a-fallback-{invocation.database_suffix}"
    )
    next_build_root.mkdir()
    (next_build_root / "mutation-canary").write_text("must be removed\n")
    invocation.receipt.write_text(
        json.dumps(
            {
                "state": "running",
                "database": database,
                "database_dropped": False,
                "storage_root": str(storage_root),
                "storage_removed": False,
                "next_build_root": str(next_build_root),
                "next_build_removed": False,
                "recorded_process_groups": [],
                "api_port": invocation.api_port,
                "proxy_port": invocation.proxy_port,
                "next_port": invocation.next_port,
            }
        )
        + "\n"
    )
    stopped_process = subprocess.Popen(
        (sys.executable, "-c", "pass"), start_new_session=True
    )
    stopped_process.wait(timeout=5)

    try:
        _emergency_stop_launcher(stopped_process, invocation.receipt)

        cleaned = json.loads(invocation.receipt.read_text())
        assert cleaned["state"] == "cleaned"
        assert cleaned["next_build_removed"] is True
        assert not next_build_root.exists()
        assert not storage_root.exists()
        assert not _database_exists(database)
    finally:
        if next_build_root.exists():
            shutil.rmtree(next_build_root)
        if storage_root.exists():
            shutil.rmtree(storage_root)
        if _database_exists(database):
            with psycopg.connect(
                admin_url.render_as_string(hide_password=False), autocommit=True
            ) as connection:
                connection.execute(
                    sql.SQL("DROP DATABASE {}").format(sql.Identifier(database))
                )


def test_terminating_launcher_cleans_the_live_harness(tmp_path: Path) -> None:
    processes: list[subprocess.Popen[bytes]] = []
    receipt_roots: list[Path] = []
    log_paths: list[Path] = []
    logs: list[BinaryIO] = []
    for index in range(2):
        receipt_root = tmp_path / f"receipts-{index}"
        receipt_root.mkdir()
        log_path = tmp_path / f"launcher-{index}.log"
        log = log_path.open("wb")
        environment = os.environ.copy()
        environment.update(
            {
                "GE_P1_109_RECEIPT_ROOT": str(receipt_root),
            }
        )
        processes.append(
            subprocess.Popen(
                (
                    sys.executable,
                    str(Path(__file__).with_name("p1_109_playwright.py")),
                ),
                env=environment,
                start_new_session=True,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        )
        receipt_roots.append(receipt_root)
        log_paths.append(log_path)
        logs.append(log)
    receipts: list[Path | None] = [None] * len(processes)
    running: list[dict] = [{} for _process in processes]
    deadline = time.monotonic() + 90
    try:
        while time.monotonic() < deadline:
            for index, (process, receipt_root) in enumerate(
                zip(processes, receipt_roots, strict=True)
            ):
                candidates = list(receipt_root.glob("*.json"))
                if candidates:
                    receipts[index] = candidates[0]
                    with suppress(json.JSONDecodeError):
                        running[index] = json.loads(candidates[0].read_text())
                if process.poll() is not None:
                    raise AssertionError(
                        f"launcher {index} exited before cancellation: "
                        f"{process.returncode}"
                    )
            if all(
                payload.get("startup_phase") == "build"
                and len(payload.get("recorded_process_groups", [])) >= 2
                for payload in running
            ):
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"launchers never entered live builds: {running!r}")

        for process in processes:
            process.send_signal(signal.SIGTERM)
        for index, (process, receipt) in enumerate(
            zip(processes, receipts, strict=True)
        ):
            returncode = process.wait(timeout=40)
            logs[index].flush()
            assert returncode == 128 + signal.SIGTERM, log_paths[index].read_text()
            assert receipt is not None
            cleaned = json.loads(receipt.read_text())
            storage_root = Path(cleaned["storage_root"])
            next_build_root = Path(cleaned["next_build_root"])

            assert cleaned["state"] == "cleaned"
            assert cleaned["database_dropped"] is True
            assert cleaned["storage_removed"] is True
            assert cleaned["next_build_removed"] is True
            assert not storage_root.exists()
            assert not next_build_root.exists()
            assert not _database_exists(cleaned["database"])
            assert all(
                not _group_exists(group) for group in cleaned["recorded_process_groups"]
            )
            assert all(
                _port_is_closed(cleaned[name])
                for name in ("api_port", "proxy_port", "next_port")
            )
    finally:
        for process, receipt in zip(processes, receipts, strict=True):
            _emergency_stop_launcher(process, receipt)
        for log in logs:
            log.close()
