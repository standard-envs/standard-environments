"""GET /jobs/active answers an idle lookup with 204 only when the caller asks."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ge_api.deps import get_current_user, get_session
from ge_api.routers import jobs as jobs_router
from ge_api.schemas import JobSubmissionRead
from ge_api.services.jobs import ActiveJobInvariantError
from ge_core.ports.identity import Principal, Role

TASK = UUID("138920ac-ccea-4887-b7f7-d8e53cd0d2f3")
REVISION = UUID("a21c4102-86f0-408d-b39e-00b0a4f3aa42")
JOB = UUID("7db115b0-5575-4d8a-a6f1-dd2481988ceb")
NO_JOB = "no active job for this principal and run subject"


def _client(monkeypatch: pytest.MonkeyPatch, lookup: AsyncMock) -> TestClient:
    """Serve the jobs router with the principal and both lookups replaced."""
    monkeypatch.setattr(jobs_router, "active_task_job", lookup)
    monkeypatch.setattr(jobs_router, "active_draft_job", lookup)
    app = FastAPI()
    app.include_router(jobs_router.router)
    app.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="owner", role=Role.CONTRIBUTOR
    )
    app.dependency_overrides[get_session] = lambda: AsyncMock()
    return TestClient(app)


def test_an_idle_lookup_stays_404_unless_the_caller_asks_for_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No active job is 404 with its detail, and 204 with an empty body on request.

    Both subject forms opt in the same way. Dropping the flag, or answering 204
    with a body, fails this.
    """
    client = _client(monkeypatch, AsyncMock(return_value=None))

    for params in ({"task_id": str(TASK)}, {"draft_revision_id": str(REVISION)}):
        idle = client.get("/jobs/active", params=params)
        assert idle.status_code == 404
        assert idle.json() == {"detail": NO_JOB}

        empty = client.get("/jobs/active", params={**params, "empty_if_idle": "true"})
        assert empty.status_code == 204
        assert empty.content == b""


def test_a_found_job_stays_200_when_the_caller_asks_for_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """empty_if_idle changes only the idle branch: a found job is still its body."""
    job = SimpleNamespace(job_id=JOB, task_id=TASK)
    monkeypatch.setattr(
        jobs_router,
        "_read",
        AsyncMock(
            return_value=JobSubmissionRead(
                job_id=JOB,
                task_id=TASK,
                kind="harbor_run",
                status="running",
                submitted_at=datetime(2026, 8, 19, 9, tzinfo=UTC),
            )
        ),
    )
    client = _client(monkeypatch, AsyncMock(return_value=job))

    found = client.get(
        "/jobs/active", params={"task_id": str(TASK), "empty_if_idle": "true"}
    )

    assert found.status_code == 200
    assert found.json()["job_id"] == str(JOB)


def test_a_conflict_stays_409_when_the_caller_asks_for_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two active jobs stay a conflict, asked for empty or not."""
    detail = "multiple active jobs exist for this principal and task"
    client = _client(
        monkeypatch, AsyncMock(side_effect=ActiveJobInvariantError(detail))
    )

    conflict = client.get(
        "/jobs/active", params={"task_id": str(TASK), "empty_if_idle": "true"}
    )

    assert conflict.status_code == 409
    assert conflict.json() == {"detail": detail}


def test_a_lookup_names_one_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both subjects, or neither, is 422, and the flag does not relax that."""
    client = _client(monkeypatch, AsyncMock(return_value=None))

    both = client.get(
        "/jobs/active",
        params={
            "task_id": str(TASK),
            "draft_revision_id": str(REVISION),
            "empty_if_idle": "true",
        },
    )
    neither = client.get("/jobs/active", params={"empty_if_idle": "true"})

    assert both.status_code == 422
    assert neither.status_code == 422
