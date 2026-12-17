"""Trial detail and human-review job readability follow the exact job-detail ACL."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalysisTarget, JobSubmission, Task, Trial
from ge_api.routers import jobs as job_routes
from ge_api.routers import trials as trial_routes
from ge_api.schemas import TrialDetail
from ge_api.services import analyses as analyses_service
from ge_api.services import human_review_results
from ge_api.services import trial_projection as projection
from ge_api.services.task_access import visible_to
from ge_api.services.visibility import (
    grades_own_run,
    job_detail_granted_to,
    job_owned,
    job_readable_to,
    public_task_trial_clause,
    trial_readable_to,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
CONTRIBUTOR = Principal(user_id="contributor", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
FINISHED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _Result(list[Any]):
    """An execute result supporting `.all()`, `.first()`, and iteration."""

    def all(self) -> list[Any]:
        """Return every synthetic row."""
        return list(self)

    def first(self) -> Any | None:
        """Return the first synthetic row, or None."""
        return self[0] if self else None


def _compile_pg(expr: sa.ClauseElement) -> str:
    """Compile *expr* with PostgreSQL literal binds for predicate checks."""
    return str(
        expr.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


def _trial(
    *,
    trial_id: UUID | None = None,
    job_id: UUID | None = None,
    task_id: UUID | None = None,
) -> Trial:
    """Return a synthetic scored trial owned by `OWNER`."""
    return Trial(
        trial_id=trial_id or uuid4(),
        job_id=job_id,
        trial_name="task__001",
        trial_uri="file:///op/jobs/task__001",
        task_id=task_id,
        task_name="task",
        agent_name="codex",
        model_name="gpt-6",
        credential_source=CredentialSource.UNKNOWN,
        submitted_by=OWNER.user_id,
        owner_only=False,
        finished_at=FINISHED,
        harbor_payload={"agent_result": {"n_output_tokens": 5}},
    )


def _job(
    job_id: UUID,
    *,
    submitted_by: str = OWNER.user_id,
    owner_only: bool = False,
    status: str = RunStatus.SUCCEEDED,
) -> JobSubmission:
    """Return a synthetic harbor run job."""
    job = JobSubmission(
        job_id=job_id,
        task_id=uuid4(),
        kind="harbor_run",
        status=status,
        submitted_by=submitted_by,
        harbor_job_config={"owner_only": True} if owner_only else {},
    )
    job.env = []
    return job


def test_job_readable_to_matches_job_detail_acl_without_public_task_grant() -> None:
    """`job_readable_to` pairs ownership with `job_detail_granted_to` only."""
    job_id = uuid4()
    contributor_job = job_readable_to(CONTRIBUTOR, (job_id,), board=True)
    expected = sa.or_(
        job_owned(CONTRIBUTOR),
        job_detail_granted_to(CONTRIBUTOR, (job_id,), board=True),
    )
    assert _compile_pg(contributor_job) == _compile_pg(expected)

    trial_branches = [
        _compile_pg(c) for c in trial_readable_to(CONTRIBUTOR).clauses[-1].clauses
    ]
    grant_branches = [
        _compile_pg(c)
        for c in job_detail_granted_to(CONTRIBUTOR, (job_id,), board=True)
        .clauses[-1]
        .clauses
    ]
    assert len(trial_branches) == 5
    assert len(grant_branches) == 3
    public_sql = _compile_pg(public_task_trial_clause())
    grades_sql = _compile_pg(grades_own_run(CONTRIBUTOR))
    assert not any(branch == public_sql for branch in grant_branches)
    assert not any(branch == grades_sql for branch in grant_branches)

    admin_sql = _compile_pg(job_readable_to(ADMIN, (job_id,), board=True))
    assert "owner_only" in admin_sql


@pytest.mark.parametrize(
    ("viewer", "owner_only", "grant_answer", "allowed"),
    [
        (OWNER, False, None, True),
        (ADMIN, False, None, True),
        (ADMIN, True, False, False),
        (CONTRIBUTOR, False, True, True),
        (CONTRIBUTOR, False, False, False),
        (CONTRIBUTOR, False, None, False),
    ],
)
async def test_readable_job_preserves_404_refusals_across_acl_cases(
    viewer: Principal, owner_only: bool, grant_answer: bool | None, allowed: bool
) -> None:
    """Direct `GET /jobs/{id}` refuses denied non-owners and private admin reads."""
    job_id = uuid4()
    job = _job(job_id, owner_only=owner_only)
    session = SimpleNamespace(
        get=AsyncMock(return_value=job),
        scalar=AsyncMock(return_value=grant_answer),
    )
    if allowed:
        assert (
            await job_routes._readable_job(session, viewer, job_id, board=True) is job
        )
    else:
        with pytest.raises(HTTPException) as exc:
            await job_routes._readable_job(session, viewer, job_id, board=True)
        assert exc.value.status_code == 404
        assert exc.value.detail == f"no job {job_id}"


@pytest.mark.parametrize(
    ("task_readable", "job_readable"),
    [(False, False), (True, False), (False, True), (True, True)],
)
async def test_get_trial_projects_navigation_task_and_readable_job_in_one_query(
    monkeypatch: pytest.MonkeyPatch, task_readable: bool, job_readable: bool
) -> None:
    """`get_trial` resolves task and job targets independently in one UNION ALL."""
    task_id, job_id = uuid4(), uuid4()
    trial = _trial(task_id=task_id, job_id=job_id)
    retained = TrialDetail.model_validate(
        projection.trial_read(trial, CONTRIBUTOR, scored=True).model_dump()
    )
    monkeypatch.setattr(
        trial_routes, "load_trial_detail", AsyncMock(return_value=retained)
    )
    rows: list[tuple[str, UUID]] = []
    if task_readable:
        rows.append(("task", task_id))
    if job_readable:
        rows.append(("job", job_id))
    session = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(rows)), close=AsyncMock()
    )

    response = await trial_routes.get_trial(CONTRIBUTOR, session, None, trial.trial_id)

    session.execute.assert_awaited_once()
    stmt = session.execute.await_args.args[0]
    expected = sa.union_all(
        sa.select(sa.literal("task"), Task.task_id).where(
            Task.task_id == task_id, visible_to(CONTRIBUTOR)
        ),
        sa.select(sa.literal("job"), JobSubmission.job_id).where(
            JobSubmission.job_id == job_id,
            job_readable_to(CONTRIBUTOR, (job_id,), board=True),
        ),
    )
    assert _compile_pg(stmt) == _compile_pg(expected)
    wire = response.model_dump(mode="json")
    assert wire["task_id"] == str(task_id)
    assert wire["job_id"] == str(job_id)
    assert wire["navigation_task_id"] == (str(task_id) if task_readable else None)
    assert wire["readable_job_id"] == (str(job_id) if job_readable else None)
    assert "navigation_task_id" not in retained.model_dump()
    assert "readable_job_id" not in retained.model_dump()


async def test_get_trial_skips_target_query_when_task_and_job_are_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trial with neither task nor job makes no target lookup query."""
    trial = _trial(task_id=None, job_id=None)
    retained = TrialDetail.model_validate(
        projection.trial_read(trial, CONTRIBUTOR, scored=False).model_dump()
    )
    monkeypatch.setattr(
        trial_routes, "load_trial_detail", AsyncMock(return_value=retained)
    )
    session = SimpleNamespace(execute=AsyncMock(), close=AsyncMock())

    response = await trial_routes.get_trial(CONTRIBUTOR, session, None, trial.trial_id)

    session.execute.assert_not_awaited()
    assert response.navigation_task_id is None
    assert response.readable_job_id is None


@pytest.mark.parametrize("regrade", [False, True])
@pytest.mark.parametrize("job_readable", [False, True])
async def test_trial_review_projects_readable_job_id_for_run_job(
    regrade: bool, job_readable: bool
) -> None:
    """Human review checks `job_readable_to` against `run_job`, including regrades."""
    trial_id, trial_job_id = uuid4(), uuid4()
    run_trial_id = uuid4() if regrade else trial_id
    run_job_id = uuid4() if regrade else trial_job_id
    execute_rows: list[list[Any]] = [
        [(trial_id, run_trial_id, run_job_id)] if regrade else [],
        [(run_job_id, "execution_integrity", True, True)],
        [(run_job_id, False)],
        [],
        [],
        [],
    ]
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[_Result(r) for r in execute_rows]),
        scalars=AsyncMock(side_effect=[[run_trial_id]] if regrade else []),
        scalar=AsyncMock(return_value=run_job_id if job_readable else None),
    )

    result = await human_review_results.trial_review(
        session, CONTRIBUTOR, trial_id, trial_job_id
    )

    assert result.job_id == run_job_id
    assert result.readable_job_id == (run_job_id if job_readable else None)
    session.scalar.assert_awaited_once()
    compiled = _compile_pg(session.scalar.await_args.args[0])
    assert str(run_job_id) in compiled
    if regrade:
        assert str(trial_job_id) not in compiled


@pytest.mark.parametrize("has_launch", [False, True])
async def test_trial_review_skips_job_readability_query_when_review_disabled(
    has_launch: bool,
) -> None:
    """Skip job-readability query when preference is missing or review is disabled."""
    trial_id, job_id = uuid4(), uuid4()
    execute_rows: list[list[Any]] = (
        [
            [],
            [(job_id, "execution_integrity", False, True)],
            [],
            [],
            [],
        ]
        if has_launch
        else [[], [], []]
    )
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[_Result(r) for r in execute_rows]),
        scalars=AsyncMock(),
        scalar=AsyncMock(),
    )

    result = await human_review_results.trial_review(
        session, CONTRIBUTOR, trial_id, job_id
    )

    assert result.job_id == job_id
    assert result.readable_job_id is None
    if has_launch:
        assert result.human_preference is not None
        assert result.human_preference.review_enabled is False
    else:
        assert result.human_preference is None
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize(
    ("viewer", "shared_read", "shared_ids", "allowed"),
    [
        (OWNER, False, [], True),
        (ADMIN, False, [], True),
        (CONTRIBUTOR, False, ["job"], False),
        (CONTRIBUTOR, True, ["job"], True),
        (CONTRIBUTOR, True, [], False),
    ],
)
async def test_analyses_resolve_target_separates_launch_from_shared_report_read(
    viewer: Principal, shared_read: bool, shared_ids: list[str], allowed: bool
) -> None:
    """Launch admits owner/admin only; shared report reads also admit `shared_job`."""
    job_id = uuid4()
    job = _job(job_id)
    spec = analyses_service.AnalysisTargetSpec(
        kind=AnalysisTarget.JOBS, job_ids=(job_id,)
    )
    resolved_shared = [job_id] if shared_ids else []
    session = SimpleNamespace(scalars=AsyncMock(side_effect=[[job], resolved_shared]))

    if allowed:
        rows = await analyses_service.resolve_target(
            session, spec, viewer, shared_read=shared_read
        )
        assert rows == [job]
    else:
        with pytest.raises(analyses_service.AnalysisTargetMissing):
            await analyses_service.resolve_target(
                session, spec, viewer, shared_read=shared_read
            )
