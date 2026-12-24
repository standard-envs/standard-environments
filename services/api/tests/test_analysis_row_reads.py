"""Reading a jobs target's analyses from a request body."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, JobSubmission, Trial
from ge_api.deps import get_current_user, get_session
from ge_api.routers import analyses
from ge_api.services.analyses import (
    AnalysisFacts,
    AnalysisTargetMissing,
    readable_history_jobs,
    resolve_target,
    target_spec,
)
from ge_core.ports.identity import Principal, Role

_ROW_JOBS = 362


def _analysis() -> Analysis:
    """One stored jobs analysis the list returns."""
    now = datetime(2026, 12, 16, tzinfo=UTC)
    return Analysis(
        analysis_id=uuid4(),
        target_kind="jobs",
        status=AnalysisStatus.READY,
        public_inputs=True,
        owner_only=False,
        producer="run-analysis@0.4.0",
        created_at=now,
    )


@pytest.fixture
def app() -> FastAPI:
    """Mount the router with a contributor and a mocked session."""
    application = FastAPI()
    application.include_router(analyses.router)
    application.dependency_overrides[get_current_user] = lambda: Principal(
        user_id="contributor", role=Role.CONTRIBUTOR
    )
    application.dependency_overrides[get_session] = lambda: object()
    return application


@pytest.mark.asyncio
async def test_jobs_target_is_read_from_the_body(monkeypatch, app: FastAPI) -> None:
    """362 job ids arrive in the body and all reach the list, with none in the URL."""
    job_ids = [uuid4() for _ in range(_ROW_JOBS)]
    row = _analysis()
    facts = AnalysisFacts(
        job_ids={row.analysis_id: job_ids},
        trial_ids={},
        current_revisions={},
        readable=frozenset({row.analysis_id}),
        source_ids={},
        stale=frozenset(),
        cancellable=frozenset(),
        deletable=frozenset(),
    )
    listed = AsyncMock(return_value=([(row, "Contributor")], facts))
    facts_spy = AsyncMock(return_value=facts)
    monkeypatch.setattr(analyses, "list_analyses", listed)
    monkeypatch.setattr(analyses, "analysis_facts", facts_spy)
    monkeypatch.setattr(
        analyses, "_target", AsyncMock(return_value=[object() for _ in job_ids])
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/analyses/by-jobs", json={"job_ids": [str(job_id) for job_id in job_ids]}
        )

    assert response.status_code == 200
    assert "job_id" not in str(response.request.url)
    # The target is checked for this caller before anything is listed.
    target = analyses._target.await_args
    assert target.args[2].user_id == "contributor"
    assert target.kwargs == {"shared_read": True}
    assert listed.await_args.kwargs["limit"] is None
    assert listed.await_args.kwargs["comparisons"] is False
    spec = listed.await_args.args[1]
    assert spec.job_ids == tuple(job_ids)
    assert [item["analysis_id"] for item in response.json()] == [str(row.analysis_id)]
    facts_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_jobs_target_without_ids_is_refused(app: FastAPI) -> None:
    """A body naming no jobs names no target."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/analyses/by-jobs", json={"job_ids": []})

    assert response.status_code == 422


def test_three_hundred_sixty_two_ids_fit_without_a_cap() -> None:
    """The body bounds the list only by being non-empty, as a row names 362 jobs."""
    from ge_api.schemas import AnalysisJobsRead

    body = AnalysisJobsRead(
        job_ids=[UUID(int=index) for index in range(1, _ROW_JOBS + 1)]
    )
    assert len(body.job_ids) == _ROW_JOBS


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.usefixtures("unpinned")
async def test_history_rejects_first_missing_job_before_listing(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A combined read checks every requested job and names the first miss."""
    session = AsyncMock()
    jobs = [str(uuid4()) for _ in range(4)]
    session.execute.return_value = Mock()
    session.execute.return_value.all.return_value = [
        (UUID(jobs[3]),),
        (UUID(jobs[0]),),
    ]
    app.dependency_overrides[get_session] = lambda: session
    listed = AsyncMock()
    monkeypatch.setattr(analyses, "list_analyses", listed)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if method == "POST":
            response = await client.post("/analyses/by-jobs", json={"job_ids": jobs})
        else:
            response = await client.get("/analyses", params={"job_id": jobs})
    assert response.status_code == 404
    assert response.json() == {"detail": f"no job {jobs[1]}"}
    listed.assert_not_awaited()
    session.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("unpinned")
@pytest.mark.parametrize(
    "read", [readable_history_jobs, resolve_target], ids=["history", "launch"]
)
@pytest.mark.parametrize(
    ("trial_jobs", "refusal"),
    [
        ((0, 1, 2), "no trial {trials[2]} in the named jobs"),
        ((0, 0, 0), "job {jobs[1]} has none of the named trials"),
    ],
    ids=["stray-trial", "job-without-a-trial"],
)
async def test_named_trials_that_do_not_fit_the_named_jobs_are_refused(
    read: Callable[..., Any],
    trial_jobs: tuple[int, ...],
    refusal: str,
) -> None:
    """Each named trial is of a named job, and each named job has one, on both reads."""
    jobs = [uuid4() for _ in range(3)]
    trials = [uuid4() for _ in range(3)]
    session = AsyncMock()
    # The caller owns both named jobs, so only their trials can refuse the target.
    session.scalars.return_value = [
        JobSubmission(job_id=job_id, submitted_by="contributor") for job_id in jobs[:2]
    ]
    named_jobs = [[(job_id,) for job_id in jobs[:2]]]
    session.execute.return_value = Mock()
    session.execute.return_value.all.side_effect = [
        *(named_jobs if read is readable_history_jobs else []),
        [(trial, jobs[index]) for trial, index in zip(trials, trial_jobs, strict=True)],
    ]
    spec = target_spec(round_id=None, group_id=None, job_ids=jobs[:2], trial_ids=trials)
    caller = Principal(user_id="contributor", role=Role.CONTRIBUTOR)

    with pytest.raises(AnalysisTargetMissing) as refused:
        await read(session, spec, caller)

    assert str(refused.value) == refusal.format(jobs=jobs, trials=trials)
    # A mock answers any query, so only the condition shows which trials are read.
    asked = session.execute.await_args.args[0].whereclause.compile()
    named = Trial.trial_id.in_(spec.trial_ids).compile()
    assert (str(asked), asked.params) == (str(named), named.params)
