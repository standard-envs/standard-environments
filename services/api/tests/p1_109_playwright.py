"""Unique-process launcher for the live Playwright API project."""

from __future__ import annotations

import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[3]
WEB_ROOT = REPO_ROOT / "web"
HARNESS = Path(__file__).with_name("p1_109_harness.py")
DATABASE_PREFIX = "ge_test_p1_109_b1a"


class _TokenHex(Protocol):
    def __call__(self, size: int) -> str: ...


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

    token = token_hex(6)
    if re.fullmatch(r"[0-9a-f]{12}", token) is None:
        raise ValueError(
            "the live Playwright token must be twelve lowercase hex digits"
        )
    suffix = f"_pw_{token}"
    database_url = url.set(database=f"{DATABASE_PREFIX}{suffix}").render_as_string(
        hide_password=False
    )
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


def _stop_harness(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def main(argv: Sequence[str] | None = None) -> int:
    with tempfile.TemporaryDirectory(prefix="ge-p1-109-playwright-") as raw_root:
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
        harness = subprocess.Popen(
            command,
            cwd=REPO_ROOT,
            env=harness_environment,
            start_new_session=True,
        )
        try:
            _wait_until_running(harness, invocation.receipt, timeout=300)
            playwright_environment = os.environ.copy()
            playwright_environment.update(invocation.playwright_environment())
            result = subprocess.run(
                (
                    "pnpm",
                    "exec",
                    "playwright",
                    "test",
                    "--config",
                    "playwright.api.config.ts",
                    *(argv or ()),
                ),
                cwd=WEB_ROOT,
                env=playwright_environment,
                check=False,
            )
            return result.returncode
        finally:
            _stop_harness(harness)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
