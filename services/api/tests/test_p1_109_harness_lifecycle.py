"""Focused lifecycle proof for ticket 109's isolated live-test supervisor."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import psycopg
import pytest
from p1_109_harness import (
    DATABASE_NAME,
    DEFAULT_DSN,
    REPO_ROOT,
    P1109Harness,
    validated_database_url,
)
from psycopg import sql


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _read_receipt(receipt: Path) -> dict:
    return json.loads(receipt.read_text())


def _wait_for_cold_build(
    process: subprocess.Popen[bytes], receipt: Path, barrier: Path
) -> dict:
    deadline = time.monotonic() + 60
    last_receipt: dict = {}
    while time.monotonic() < deadline:
        if process.poll() is not None:
            pytest.fail(
                f"harness exited before cold-build cancellation: {process.returncode}"
            )
        if receipt.exists():
            with suppress(json.JSONDecodeError):
                last_receipt = _read_receipt(receipt)
        if (
            barrier.exists()
            and last_receipt.get("state") == "starting"
            and last_receipt.get("startup_phase") == "build"
            and len(last_receipt.get("recorded_process_groups", [])) >= 2
        ):
            return last_receipt
        time.sleep(0.05)
    pytest.fail(f"harness never reached blocked cold build; receipt={last_receipt!r}")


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


def _database_exists(database_url: str) -> bool:
    url = validated_database_url(database_url)
    admin_url = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with psycopg.connect(admin_url, autocommit=True) as connection:
        row = connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (DATABASE_NAME,)
        ).fetchone()
    return row is not None


def test_child_environment_overrides_ambient_nonlocal_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GE_ENVIRONMENT_NAME", "production")
    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__ROOT", str(tmp_path / "wrong-blobs"))
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    monkeypatch.setenv("GE_IDENTITY__DEV_HEADER", "X-Ambient-User")
    monkeypatch.setenv("GE_IDENTITY__DEV_DEFAULT_USER_ID", "ambient-user")
    monkeypatch.setenv(
        "GE_IDENTITY__DEV_FIXTURES_PATH", str(tmp_path / "wrong-principals.json")
    )
    monkeypatch.setenv("GE_RUNNER__ENVIRONMENT", "gcpbatch")
    monkeypatch.setenv("GE_RUNNER__WORK_DIR", str(tmp_path / "wrong-runs"))
    monkeypatch.setenv("GE_QUEUE__BACKEND", "postgres")
    monkeypatch.setenv("GE_METER__BACKEND", "litellm")
    monkeypatch.setenv("GE_SECRETS__BACKEND", "gcp")
    harness = P1109Harness(DEFAULT_DSN)
    try:
        environment = harness._base_environment()
        root = harness.storage_root
        assert environment["GE_ENVIRONMENT_NAME"] == "local"
        assert environment["GE_STORAGE__BACKEND"] == "local"
        assert environment["GE_STORAGE__ROOT"] == str(root / "blobs")
        assert environment["GE_IDENTITY__BACKEND"] == "dev_header"
        assert environment["GE_IDENTITY__DEV_HEADER"] == "X-Dev-User"
        assert environment["GE_IDENTITY__DEV_DEFAULT_USER_ID"] == "dev-contributor"
        fixtures_path = Path(environment["GE_IDENTITY__DEV_FIXTURES_PATH"])
        assert fixtures_path.is_relative_to(root)
        fixture_ids = {
            item["user_id"] for item in json.loads(fixtures_path.read_text())
        }
        assert fixture_ids == {
            "dev-admin",
            "dev-contributor",
            "dev-lab",
            "dev-reviewer",
        }
        assert environment["GE_RUNNER__ENVIRONMENT"] == "docker"
        assert environment["GE_RUNNER__WORK_DIR"] == str(root / "runs")
        assert environment["GE_QUEUE__BACKEND"] == "memory"
        assert environment["GE_METER__BACKEND"] == "noop"
        assert environment["GE_SECRETS__BACKEND"] == "file"
        assert environment["GE_SECRETS__ROOT"] == str(root / "secrets")
    finally:
        shutil.rmtree(harness.storage_root)


def test_database_validator_requires_the_env_derived_harness_database() -> None:
    unique_name = f"{DATABASE_NAME}_pw_a1b2c3d4e5f6"
    assert validated_database_url(DEFAULT_DSN).database == DATABASE_NAME
    with pytest.raises(ValueError, match=f"expected {DATABASE_NAME!r}"):
        validated_database_url(
            f"postgresql+asyncpg://ge:ge@127.0.0.1:5432/{unique_name}"
        )


def _emergency_cleanup(
    process: subprocess.Popen[bytes], receipt: Path, database_url: str
) -> None:
    recorded_groups: list[int] = []
    storage_root: Path | None = None
    if receipt.exists():
        with suppress(json.JSONDecodeError):
            payload = _read_receipt(receipt)
            recorded_groups = payload.get("recorded_process_groups", [])
            storage_root = Path(payload["storage_root"])
    for process_group in [process.pid, *recorded_groups]:
        with suppress(ProcessLookupError):
            os.killpg(process_group, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    if storage_root is not None and storage_root.exists():
        shutil.rmtree(storage_root)

    url = validated_database_url(database_url)
    admin_url = url.set(drivername="postgresql", database="postgres").render_as_string(
        hide_password=False
    )
    with (
        suppress(psycopg.Error),
        psycopg.connect(admin_url, autocommit=True) as connection,
    ):
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (DATABASE_NAME,),
        )
        connection.execute(
            sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(DATABASE_NAME))
        )


@pytest.mark.parametrize("shutdown_signal", [signal.SIGTERM, signal.SIGINT])
def test_cold_start_signal_cleans_every_owned_resource(
    shutdown_signal: signal.Signals, tmp_path: Path
) -> None:
    database_url = DEFAULT_DSN
    validated_database_url(database_url)
    api_port, proxy_port, next_port = (_free_port(), _free_port(), _free_port())
    receipt = tmp_path / f"receipt-{shutdown_signal.name}.json"
    barrier = tmp_path / f"barrier-{shutdown_signal.name}"
    process = subprocess.Popen(
        (
            sys.executable,
            str(Path(__file__).with_name("p1_109_harness.py")),
            "serve",
            "--database-url",
            database_url,
            "--api-port",
            str(api_port),
            "--proxy-port",
            str(proxy_port),
            "--next-port",
            str(next_port),
            "--receipt",
            str(receipt),
            "--startup-barrier",
            str(barrier),
        ),
        cwd=REPO_ROOT,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        starting = _wait_for_cold_build(process, receipt, barrier)
        recorded_groups = starting["recorded_process_groups"]
        storage_root = Path(starting["storage_root"])

        started_shutdown = time.monotonic()
        process.send_signal(shutdown_signal)
        return_code = process.wait(timeout=25)
        cleanup_seconds = time.monotonic() - started_shutdown
        cleaned = _read_receipt(receipt)

        assert return_code == 0
        assert cleanup_seconds < 25
        assert cleaned["state"] == "cleaned"
        assert cleaned["database"] == DATABASE_NAME
        assert cleaned["database_dropped"] is True
        assert cleaned["storage_root"] == str(storage_root)
        assert cleaned["storage_removed"] is True
        assert cleaned["recorded_process_groups"] == recorded_groups
        assert cleaned["startup_phase"] == "build"
        assert cleaned["cancelled_by_signal"] == shutdown_signal.name
        assert not storage_root.exists()
        assert not _database_exists(database_url)
        assert all(not _group_exists(group) for group in recorded_groups)
        assert all(_port_is_closed(port) for port in (api_port, proxy_port, next_port))
    finally:
        if process.poll() is None or _database_exists(database_url):
            _emergency_cleanup(process, receipt, database_url)
