"""HTTP route tests for `GET /trials/{trial_id}/analysis` absence opt-in."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.deps import get_current_user, get_session
from ge_api.routers import trials
from ge_core.ports.identity import Principal, Role

USER = Principal(user_id="user-contrib", role=Role.CONTRIBUTOR)
CREATED = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _make_app(session: Any, principal: Principal = USER) -> FastAPI:
    """Mount the trials router with mocked user and database session deps."""
    app = FastAPI()
    app.include_router(trials.router)

    async def _user() -> Principal:
        """Return the test principal."""
        return principal

    async def _db():
        """Yield the mocked session."""
        yield session

    app.dependency_overrides[get_current_user] = _user
    app.dependency_overrides[get_session] = _db
    return app


def _session(*, trial: Any, analysis: Any = None, job: Any = None) -> SimpleNamespace:
    """Build a session mock answering visibility, latest-analysis, and job reads."""
    return SimpleNamespace(
        scalar=AsyncMock(side_effect=[trial, analysis]),
        get=AsyncMock(return_value=job),
    )


@pytest.mark.asyncio
async def test_get_trial_analysis_returns_204_when_opt_in_and_absent() -> None:
    """Opting in with `empty_if_absent=true` returns 204 when no attempt exists."""
    trial_id = uuid4()
    session = _session(trial=SimpleNamespace(trial_id=trial_id), analysis=None)
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/trials/{trial_id}/analysis",
            params={"empty_if_absent": "true"},
        )

    assert response.status_code == 204
    assert response.content == b""
    assert session.scalar.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"empty_if_absent": "false"}])
async def test_get_trial_analysis_preserves_default_404_when_absent(
    params: dict[str, str],
) -> None:
    """Default and `empty_if_absent=false` preserve the 404 detail when absent."""
    trial_id = uuid4()
    session = _session(trial=SimpleNamespace(trial_id=trial_id), analysis=None)
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/trials/{trial_id}/analysis", params=params)

    assert response.status_code == 404
    assert response.json() == {"detail": f"no analysis for trial {trial_id}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"empty_if_absent": "true"}])
async def test_get_trial_analysis_returns_attempt_payload_when_present(
    params: dict[str, str],
) -> None:
    """Existing latest analysis returns 200 and full payload regardless of opt-in."""
    trial_id, job_id = uuid4(), uuid4()
    analysis = SimpleNamespace(
        job_id=job_id,
        source_trial_id=trial_id,
        agent="codex",
        model="gpt-5.2",
        created_at=CREATED,
        result_recorded_at=CREATED,
        report={"summary": "Checked trajectory."},
        error=None,
    )
    job = SimpleNamespace(job_id=job_id, status="succeeded", last_error=None)
    session = _session(
        trial=SimpleNamespace(trial_id=trial_id), analysis=analysis, job=job
    )
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/trials/{trial_id}/analysis", params=params)

    assert response.status_code == 200
    assert response.json() == {
        "job_id": str(job_id),
        "source_trial_id": str(trial_id),
        "status": "succeeded",
        "agent": "codex",
        "model": "gpt-5.2",
        "created_at": "2026-12-12T12:00:00Z",
        "result_recorded_at": "2026-12-12T12:00:00Z",
        "report_available": True,
        "report": {"summary": "Checked trajectory."},
        "error": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"empty_if_absent": "true"}])
async def test_get_trial_analysis_keeps_404_for_inaccessible_or_missing_trial(
    params: dict[str, str],
) -> None:
    """Missing or unreadable trials stay 404 before querying analyses."""
    trial_id = uuid4()
    session = _session(trial=None)
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/trials/{trial_id}/analysis", params=params)

    assert response.status_code == 404
    assert response.json() == {"detail": f"no trial {trial_id}"}
    assert session.scalar.await_count == 1


@pytest.mark.asyncio
async def test_get_trial_analysis_keeps_409_when_job_missing() -> None:
    """Missing durable job remains 409 even when `empty_if_absent=true`."""
    trial_id, job_id = uuid4(), uuid4()
    analysis = SimpleNamespace(job_id=job_id, source_trial_id=trial_id)
    session = _session(
        trial=SimpleNamespace(trial_id=trial_id), analysis=analysis, job=None
    )
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/trials/{trial_id}/analysis",
            params={"empty_if_absent": "true"},
        )

    assert response.status_code == 409
    assert response.json() == {"detail": "analysis lost its durable job"}


@pytest.mark.asyncio
async def test_get_trial_analysis_rejects_non_boolean_flag_with_422() -> None:
    """Non-boolean `empty_if_absent` query value is rejected with 422."""
    trial_id = uuid4()
    session = _session(trial=SimpleNamespace(trial_id=trial_id), analysis=None)
    app = _make_app(session)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/trials/{trial_id}/analysis",
            params={"empty_if_absent": "invalid"},
        )

    assert response.status_code == 422
    assert session.scalar.await_count == 0
