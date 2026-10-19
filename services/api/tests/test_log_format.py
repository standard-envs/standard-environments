"""API and identity-sync error lines carry the level token the alerts read."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "reconcile_workos_identities.py"
)


def _error_lines(stderr: str) -> list[str]:
    """Lines whose third whitespace token is ERROR, as `ge/error_lines` counts them."""
    return [line for line in stderr.splitlines() if line.split()[2:3] == ["ERROR"]]


def test_api_logger_error_renders_with_level_token(tmp_path):
    """An API logger's ERROR reaches stderr with the level as its third token."""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import logging, ge_api.main; "
            "logging.getLogger('ge_api.services.x').error('catalog sync broke')",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )

    [line] = _error_lines(completed.stderr)
    assert line.endswith("[ge_api.services.x] catalog sync broke")


def test_failed_identity_sync_pass_logs_an_error_line(tmp_path):
    """A failed identity-sync pass logs one ERROR line and exits 1."""
    env = {**os.environ, "GE_IDENTITY__WORKOS_CLIENT_ID": "not-a-client-id"}
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 1
    [line] = _error_lines(completed.stderr)
    assert line.endswith("[ge_identity_sync] identity sync pass failed")
