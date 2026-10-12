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


def _dropped() -> TransportError:
    """The error the store's token refresh raises when the route is gone."""
    return TransportError(
        requests.exceptions.ConnectionError(OSError(65, "No route to host"))
    )


async def test_the_continuation_read_cannot_reach_task_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR storage-503): launch also reads task.toml for continuation."""
    from ge_api.services import continuation

    async def unreachable(*_args):
        """The read's view open fails."""
        raise _dropped()

    monkeypatch.setattr(continuation, "read_bundle_files", unreachable)

    with pytest.raises(TaskStorageUnreachable):
        await continuation.read_task_continuation(object(), "sha256:" + "a" * 64)  # type: ignore[arg-type]


async def test_a_generated_tasks_evidence_read_cannot_reach_task_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR storage-503): a launch of a Skill2Env creation reads its receipt."""
    from uuid import uuid4

    from ge_api.services import skill2env

    task_id, digest = uuid4(), "sha256:" + "b" * 64
    origin = SimpleNamespace(
        task_id=task_id,
        digest=digest,
        evidence_digest="sha256:" + "c" * 64,
        validated_at=None,
    )

    async def pending(_session, tasks):
        """Nothing validated yet, so the receipt is read."""
        return dict.fromkeys(tasks, False)

    async def unreachable(*_args):
        """The receipt read fails."""
        raise _dropped()

    monkeypatch.setattr(skill2env, "runtime_validated_tasks", pending)
    monkeypatch.setattr(skill2env, "_read_evidence", unreachable)
    session = AsyncMock()
    session.execute.return_value = [(origin, "sha256:" + "d" * 64, uuid4())]

    with pytest.raises(TaskStorageUnreachable):
        await skill2env.runnable_generated_tasks(
            session,
            object(),
            [(task_id, digest)],  # type: ignore[arg-type]
        )


async def test_a_regrade_submit_cannot_reach_task_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (PR 846): a regrade's task.toml read raised its catch-all instead of the
    outage, so a regrade submit never answered 503."""
    from ge_api.services import regrade

    async def unreachable(*_args):
        """The read's view open fails."""
        raise _dropped()

    monkeypatch.setattr(regrade, "read_bundle_files", unreachable)
    task = SimpleNamespace(archive_digest="sha256:" + "e" * 64)

    with pytest.raises(TaskStorageUnreachable):
        await regrade.stored_task_regrade_reasons(task, storage=object())  # type: ignore[arg-type]
