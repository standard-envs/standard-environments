"""Trial detail and human-review job readability follow the exact job-detail ACL."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from ge_api.db.base import uuid_array
from ge_api.db.tables import AnalysisTarget, JobSubmission, Task, Trial
from ge_api.routers import jobs as job_routes
from ge_api.routers import trials as trial_routes
from ge_api.schemas import TrialDetail
from ge_api.services import analyses as analyses_service
from ge_api.services import human_review_results, visibility
from ge_api.services import trial_projection as projection
from ge_api.services.run_group_visibility import BoundViewer, viewer_statement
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

pytestmark = pytest.mark.usefixtures("unpinned")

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
    job_ids = sa.select(sa.func.unnest(uuid_array([uuid4()])))
    contributor_job = job_readable_to(CONTRIBUTOR, job_ids, board=True)
    expected = sa.or_(
        job_owned(CONTRIBUTOR),
        job_detail_granted_to(CONTRIBUTOR, job_ids, board=True),
    )
    assert _compile_pg(contributor_job) == _compile_pg(expected)

    trial_branches = [
        _compile_pg(c) for c in trial_readable_to(CONTRIBUTOR).clauses[-1].clauses
    ]
    grant_branches = [
        _compile_pg(c)
        for c in job_detail_granted_to(CONTRIBUTOR, job_ids, board=True)
        .clauses[-1]
        .clauses
    ]
    assert len(trial_branches) == 5
    assert len(grant_branches) == 3
    public_sql = _compile_pg(public_task_trial_clause())
    grades_sql = _compile_pg(grades_own_run(CONTRIBUTOR))
    assert not any(branch == public_sql for branch in grant_branches)
    assert not any(branch == grades_sql for branch in grant_branches)

    admin_sql = _compile_pg(job_readable_to(ADMIN, job_ids, board=True))
    assert "owner_only" in admin_sql


def test_job_logs_readable_to_matches_non_board_run_log_acl() -> None:
    """`job_logs_readable_to` takes no `board` switch, matches ownership plus
    non-board grants (`routers/jobs.py:_job_granted`), and excludes campaigns."""
    import inspect

    assert "board" not in inspect.signature(visibility.job_logs_readable_to).parameters
    job_ids = sa.select(sa.func.unnest(uuid_array([uuid4()])))

    contributor_logs = visibility.job_logs_readable_to(CONTRIBUTOR, job_ids)
    expected = sa.or_(
        job_owned(CONTRIBUTOR),
        job_detail_granted_to(CONTRIBUTOR, job_ids, board=False),
    )
    contributor_sql = _compile_pg(contributor_logs)
    assert contributor_sql == _compile_pg(expected)
    assert "campaign_tasks" not in contributor_sql
    assert "campaigns" not in contributor_sql
    assert "custom_benchmark_shares" in contributor_sql
    assert "organization_members" in contributor_sql
    assert "owner_only" in contributor_sql

    # Control: board=True includes campaign grants; board=False excludes them.
    board_sql = _compile_pg(job_readable_to(CONTRIBUTOR, job_ids, board=True))
    assert "campaign_tasks" in board_sql
    jobs_log_grant_sql = _compile_pg(job_routes._job_granted(CONTRIBUTOR, False))
    jobs_detail_grant_sql = _compile_pg(job_routes._job_granted(CONTRIBUTOR, True))
    assert "campaign_tasks" not in jobs_log_grant_sql
    assert "campaigns" not in jobs_log_grant_sql
    assert "campaign_tasks" in jobs_detail_grant_sql
    non_board_grant = job_detail_granted_to(CONTRIBUTOR, job_ids, board=False)
    assert _compile_pg(contributor_logs.clauses[1]) == _compile_pg(non_board_grant)

    admin_logs_sql = _compile_pg(visibility.job_logs_readable_to(ADMIN, job_ids))
    assert admin_logs_sql == _compile_pg(job_owned(ADMIN))
    assert "owner_only" in admin_logs_sql
    assert "campaign_tasks" not in admin_logs_sql


def test_every_grant_repeats_the_evidence_rule_an_admin_is_owned_by() -> None:
    """An admin's rule names no grant, so a grant that dropped the rule would show."""
    job_ids = sa.select(sa.func.unnest(uuid_array([uuid4()])))
    evidence, grants = job_detail_granted_to(ADMIN, job_ids, board=True).clauses
    assert "custom_benchmark_shares" not in _compile_pg(evidence)
    assert "custom_benchmark_shares" in _compile_pg(grants)
    readable = job_readable_to(ADMIN, job_ids, board=True).self_group()
    assert _compile_pg(readable) == _compile_pg(evidence)


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    ("build", "shape"),
    [
        (trial_routes._page_jobs, ()),
        (analyses_service._history_jobs, ()),
        (job_routes._job_granted, (True,)),
        (job_routes._job_granted, (False,)),
        (trial_routes._detail_targets, (True, True)),
        (trial_routes._detail_targets, (True, False)),
        (trial_routes._detail_targets, (False, True)),
        (human_review_results._openable_job, ()),
        (visibility._targets_query, (True, True)),
        (visibility._targets_query, (True, False)),
        (visibility._targets_query, (False, True)),
    ],
)
def test_a_kept_job_statement_is_each_roles_own(
    build: Callable[..., Any], shape: tuple[bool, ...], role: Role
) -> None:
    """The statement kept for a kind of reader equals the one built for one reader."""
    reader = Principal(user_id=f"{role}-reader", role=role)
    ids = {"task_id": uuid4(), "task_ids": [uuid4()], "job_ids": [uuid4(), uuid4()]}
    kept = viewer_statement(build, BoundViewer(is_admin=reader.is_admin), *shape)
    alone = build(reader, *shape).params(ids)
    assert _compile_pg(
        kept.params({"viewer_id": reader.user_id, **ids})
    ) == _compile_pg(alone)


def test_the_campaign_rule_is_asked_where_a_page_links_and_not_for_logs() -> None:
    """A run on a campaign's board opens its page and links to it, never its logs."""
    viewer = BoundViewer(is_admin=False)
    review = str(human_review_results._openable_job(viewer))
    workbench = str(visibility._targets_query(viewer, False, True))
    page = str(job_routes._job_granted(viewer, True))
    logs = str(job_routes._job_granted(viewer, False))
    asked = ["campaign_tasks" in sql for sql in (review, workbench, page, logs)]
    assert asked == [True, True, True, False]


@pytest.mark.parametrize(
    ("route", "stores", "board"),
    [(job_routes.get_job, 3, True), (job_routes.get_job_logs, 1, False)],
)
async def test_a_jobs_page_asks_with_the_campaign_rule_and_its_logs_without(
    route: Callable[..., Awaitable[Any]], stores: int, board: bool
) -> None:
    """Each route sends its own statement for a run someone else submitted."""
    session = SimpleNamespace(
        execute=AsyncMock(return_value=_Result()), get=AsyncMock()
    )
    session.get.return_value = _job(uuid4(), submitted_by="someone")
    with pytest.raises(HTTPException):
        await route(CONTRIBUTOR, session, *[None] * stores, uuid4())
    statement, _ = session.execute.await_args.args
    assert statement is viewer_statement(
        job_routes._job_granted, BoundViewer(is_admin=False), board
    )


async def _ask_job(viewer: Principal, job_id: UUID, session: Any) -> None:
    """`GET /jobs/{id}` of a run someone else submitted."""
    session.get.return_value = _job(job_id, submitted_by="someone")
    await job_routes._readable_job(session, viewer, job_id, board=True)


async def _ask_detail(viewer: Principal, job_id: UUID, session: Any) -> None:
    """`GET /trials/{id}` of a trial in that run."""
    trial = _trial(task_id=uuid4(), job_id=job_id)
    read = projection.trial_read(trial, viewer, scored=True).model_dump()
    with pytest.MonkeyPatch.context() as patch:
        loaded = AsyncMock(return_value=TrialDetail.model_validate(read))
        patch.setattr(trial_routes, "load_trial_detail", loaded)
        await trial_routes.get_trial(viewer, session, None, trial.trial_id)


async def _ask_workbench(viewer: Principal, job_id: UUID, session: Any) -> None:
    """A run group page's workbench links."""
    await visibility.workbench_targets(session, viewer, {uuid4()}, {job_id})


async def _ask_history(viewer: Principal, job_id: UUID, session: Any) -> None:
    """The analysis history of that run."""
    spec = analyses_service.AnalysisTargetSpec(
        kind=AnalysisTarget.JOBS, job_ids=(job_id,)
    )
    await analyses_service.readable_history_jobs(session, spec, viewer, refuse=False)


@pytest.mark.parametrize("ask", [_ask_job, _ask_detail, _ask_workbench, _ask_history])
async def test_two_readers_send_one_statement_and_their_own_values(
    ask: Callable[..., Awaitable[None]],
) -> None:
    """No reader or job is part of a kept statement: each call binds its own."""
    statements = []
    for viewer in (OWNER, CONTRIBUTOR):
        job_id = uuid4()
        rows = _Result([(True,)] if ask is _ask_job else [])
        session = SimpleNamespace(
            execute=AsyncMock(return_value=rows), get=AsyncMock(), close=AsyncMock()
        )
        await ask(viewer, job_id, session)
        ((statement, values),) = [call.args for call in session.execute.await_args_list]
        assert (values["viewer_id"], values["job_ids"]) == (viewer.user_id, [job_id])
        statements.append(statement)
    assert statements[0] is statements[1]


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
        execute=AsyncMock(return_value=_Result([(grant_answer,)])),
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
    stmt, values = session.execute.await_args.args
    job_ids = uuid_array([job_id])
    expected = sa.union_all(
        sa.select(sa.literal("task"), Task.task_id).where(
            Task.task_id == task_id, visible_to(CONTRIBUTOR)
        ),
        sa.select(sa.literal("job"), JobSubmission.job_id).where(
            JobSubmission.job_id == sa.any_(job_ids),
            job_readable_to(
                CONTRIBUTOR, sa.select(sa.func.unnest(job_ids)), board=True
            ),
        ),
    )
    assert _compile_pg(stmt.params(values)) == _compile_pg(expected)
    wire = response.model_dump(mode="json")
    assert wire["task_id"] == str(task_id)
    assert wire["job_id"] == str(job_id)
    assert wire["navigation_task_id"] == (str(task_id) if task_readable else None)
    assert wire["readable_job_id"] == (str(job_id) if job_readable else None)
    assert "navigation_task_id" not in retained.model_dump()
    assert "readable_job_id" not in retained.model_dump()


@pytest.mark.parametrize(
    "asked,expected", [({}, True), ({"grading_actions": False}, False)]
)
async def test_get_trial_works_out_the_regrade_fields_unless_told_not_to(
    monkeypatch: pytest.MonkeyPatch, asked: dict[str, bool], expected: bool
) -> None:
    """The route hands its switch to the loader that reads every task version."""
    trial = _trial()
    loaded = AsyncMock(
        return_value=TrialDetail.model_validate(
            projection.trial_read(trial, OWNER, scored=True).model_dump()
        )
    )
    monkeypatch.setattr(trial_routes, "load_trial_detail", loaded)
    session = SimpleNamespace(execute=AsyncMock(), close=AsyncMock())

    await trial_routes.get_trial(OWNER, session, None, trial.trial_id, **asked)

    assert loaded.await_args.kwargs["grading_actions"] is expected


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
        [(run_job_id,)] if job_readable else [],
        [],
    ]
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[_Result(r) for r in execute_rows]),
        scalars=AsyncMock(side_effect=[[run_trial_id]] if regrade else []),
    )

    result = await human_review_results.trial_review(
        session, CONTRIBUTOR, trial_id, trial_job_id
    )

    assert result.job_id == run_job_id
    assert result.readable_job_id == (run_job_id if job_readable else None)
    calls = [call.args for call in session.execute.await_args_list]
    ((statement, values),) = [call for call in calls if len(call) == 2]
    assert statement is viewer_statement(
        human_review_results._openable_job, BoundViewer(is_admin=False)
    )
    assert values["viewer_id"] == CONTRIBUTOR.user_id
    compiled = _compile_pg(statement.params(values))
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
    # Only the readability read binds its values beside the statement.
    assert all(len(call.args) == 1 for call in session.execute.await_args_list)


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
