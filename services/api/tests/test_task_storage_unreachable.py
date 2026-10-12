"""Admission that cannot reach task storage answers 503, not a bare 500.

The 2026-10-11 launch 500: a Wi-Fi drop surfaced from the GCS client as
google-auth's TransportError while admission opened a task's view.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import requests
from google.auth.exceptions import TransportError

from ge_api.schemas import SandboxSelection
from ge_api.services.sandbox import (
    TaskStorageUnreachable,
    resolve_run_group_sandboxes,
    resolve_sandbox,
)
from ge_core.config import Settings

TASK = SimpleNamespace(
    task_id=None,
    org="code-review-team",
    archive_digest="sha256:" + "a" * 64,
    runtime_verifier_environment_mode=None,
    runtime_has_explicit_steps=None,
    runtime_image_references=None,
)


@pytest.fixture
def unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening any task's view fails the way the logged launch did."""

    @asynccontextmanager
    async def dropped(_storage, _digest):
        """The store's token refresh lost its route."""
        raise TransportError(
            requests.exceptions.ConnectionError(OSError(65, "No route to host"))
        )
        yield  # pragma: no cover - never reached

    monkeypatch.setattr("ge_api.services.sandbox.admission_view", dropped)
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *_a, **_k: []
    )


@pytest.mark.parametrize("provider", ["gcpbatch", "docker"])
async def test_a_single_run_cannot_reach_task_storage(
    unreachable: None, provider: str
) -> None:
    """Both lanes' admission name the outage instead of leaking the client error."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"

    with pytest.raises(TaskStorageUnreachable, match="retry in a moment"):
        await resolve_sandbox(
            SandboxSelection(provider=provider, project_id="p", region="r")
            if provider == "gcpbatch"
            else SandboxSelection(provider=provider),
            settings=settings,
            storage=object(),  # type: ignore[arg-type]
            task=TASK,  # type: ignore[arg-type]
            session=AsyncMock(),
        )


async def test_a_launch_cannot_reach_task_storage(unreachable: None) -> None:
    """A benchmark launch's admission raises the same outage."""
    settings = Settings()
    settings.gcpbatch.machine_type = "n2-standard-4"

    with pytest.raises(TaskStorageUnreachable):
        await resolve_run_group_sandboxes(
            SandboxSelection(provider="gcpbatch", project_id="p", region="r"),
            settings=settings,
            tasks=[TASK],  # type: ignore[list-item]
            session=AsyncMock(),
            storage=object(),  # type: ignore[arg-type]
        )
