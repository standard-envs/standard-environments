"""A worker-local publication-key fault cannot poison controller-selected jobs."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from test_runner_selected_policy import prepared_job, selected, worker

from ge_api.db.tables import RunnerPreparationPolicy
from ge_core.ports.runner import RunHandle, RunStatus
from ge_core.runner_images import (
    RunnerImageRequest,
    RunnerPreparationFailed,
    RunnerPreparationPending,
    prepare_before_launch,
)
from ge_core.runner_publications import RunnerPublicationConfigurationError
from ge_worker.service import HOLD_RETRY
from ge_worker.testing import batch_handle_json


def test_mise_worker_loads_local_admission_path(tmp_path):
    """The documented worker command loads .env without exposing a private PEM."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    task = root.joinpath("mise.toml").read_text().split("[tasks.worker]", 1)[1]
    tmp_path.joinpath("mise.toml").write_text(
        "[tasks.worker]" + task.split("[tasks.migrate]", 1)[0]
    )
    key = tmp_path / "recovery-private.pem"
    tmp_path.joinpath(".env").write_text(
        f"GE_RUNNER_ADMISSION_PRIVATE_KEY_FILE='{key}'\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(
        '#!/bin/sh\ntest "$GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE" '
        f'= "{key}"\n'
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["mise", "run", "worker"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
async def selected_workers(session, monkeypatch):
    """Publish healthy policy before giving only one worker a broken local key."""
    request = RunnerImageRequest(
        "gcpbatch", "registry.test/ge/runner", "a" * 16, "b" * 40
    )
    reference = request.repository + ":main"
    healthy, healthy_runner = worker(session, request, reference)
    await selected(session, healthy, request, reference)
    row = await prepared_job(session, healthy, request, reference)
    broken, broken_runner = worker(session, request, reference)
    error = RunnerPublicationConfigurationError(
        "runner publication configuration: unreadable /private/key.pem"
    )

    def missing_key(provider):
        """Simulate this actor's request-construction failure after policy selection."""
        raise error

    monkeypatch.setattr(broken_runner, "runner_image_request", missing_key)
    return healthy, healthy_runner, broken, broken_runner, row, error






