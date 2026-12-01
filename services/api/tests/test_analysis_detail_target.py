"""Unit tests for jobs-targeted analysis context on AnalysisDetailRead."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import AnalysisTarget
from ge_api.routers.analyses import read_analysis
from ge_api.services.analyses import AnalysisFacts
from ge_api.services.analysis_target_context import (
    JobsTargetContext,
    _qualified_model_expr,
    jobs_target_context,
)
from ge_core.ports.identity import Principal, Role

VIEWER = Principal(user_id="viewer-1", role=Role.CONTRIBUTOR)


def _session_with_results(*results: list[tuple] | dict[str, object]) -> AsyncMock:
    """Build a mocked AsyncSession whose execute calls yield *results* in order."""
    session = AsyncMock()
    mocks = []
    for item in results:
        if isinstance(item, dict):
            mocks.append(
                MagicMock(
                    mappings=MagicMock(
                        return_value=MagicMock(one=MagicMock(return_value=item))
                    )
                )
            )
        else:
            mocks.append(MagicMock(all=MagicMock(return_value=item)))
    session.execute.side_effect = mocks
    return session


def _compile_pg(statement: object) -> str:
    """Compile a SQLAlchemy statement against PostgreSQL for predicate checks."""
    return str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[attr-defined]


def _job_row(
    job_id: UUID,
    task_id: UUID | None,
    *,
    config: dict | None = None,
) -> tuple:
    """Return one mocked JobSubmission row matching jobs_target_context's SELECT."""
    return (job_id, task_id, config if config is not None else {})


def _summary_row(
    *,
    trial_count: int = 0,
    distinct_trials: int | None = None,
    distinct_jobs: int | None = None,
    unreadable_trials: int = 0,
    hidden_task_trials: int = 0,
    task_id: UUID | None = None,
    task_id_non_null: int | None = None,
    task_id_distinct: int | None = None,
    task_name: str | None = None,
    task_name_non_null: int | None = None,
    task_name_distinct: int | None = None,
    agent_name: str | None = None,
    agent_non_null: int | None = None,
    agent_distinct: int | None = None,
    model_name: str | None = None,
    model_non_null: int | None = None,
    model_distinct: int | None = None,
) -> dict[str, object]:
    """Return one mocked single-row Trial SQL aggregate mapping."""
    if distinct_trials is None:
        distinct_trials = trial_count
    if distinct_jobs is None:
        distinct_jobs = 1 if trial_count > 0 else 0

    def _counts(
        value: object | None, non_null: int | None, distinct: int | None
    ) -> tuple[int, int]:
        """Default non-null and distinct counts from *value* when omitted by a test."""
        nn = (
            non_null
            if non_null is not None
            else (trial_count if value is not None else 0)
        )
        dist = distinct if distinct is not None else (1 if nn > 0 else 0)
        return nn, dist

    tid_nn, tid_dist = _counts(task_id, task_id_non_null, task_id_distinct)
    tn_nn, tn_dist = _counts(task_name, task_name_non_null, task_name_distinct)
    ag_nn, ag_dist = _counts(agent_name, agent_non_null, agent_distinct)
    md_nn, md_dist = _counts(model_name, model_non_null, model_distinct)
    return {
        "trial_count": trial_count,
        "distinct_trials": distinct_trials,
        "distinct_jobs": distinct_jobs,
        "unreadable_trials": unreadable_trials,
        "hidden_task_trials": hidden_task_trials,
        "task_id_non_null": tid_nn,
        "task_id_distinct": tid_dist,
        "task_id_min": str(task_id) if task_id is not None else None,
        "task_name_non_null": tn_nn,
        "task_name_distinct": tn_dist,
        "task_name_min": task_name,
        "agent_non_null": ag_nn,
        "agent_distinct": ag_dist,
        "agent_min": agent_name,
        "model_non_null": md_nn,
        "model_distinct": md_dist,
        "model_min": model_name,
    }


def _task_row(task_id: UUID, org: str = "dev-admin", name: str = "task") -> tuple:
    """Return one mocked Task visibility row matching jobs_target_context's SELECT."""
    return (task_id, org, name)


@pytest.mark.asyncio
async def test_jobs_target_context_single_trial() -> None:
    """A single-job trial aggregate populates task id, task name, agent and model."""
    job_id, task_id = uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_id, task_id)],
        _summary_row(
            trial_count=3,
            task_id=task_id,
            task_name="dev-admin/remotion-video-gen",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
        [_task_row(task_id, "dev-admin", "remotion-video-gen")],
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )
    compiled = [_compile_pg(c.args[0]) for c in session.execute.await_args_list]
    assert len(compiled) == 3
    assert "count(*)" in compiled[1].lower()
    assert "distinct" in compiled[1].lower()
    assert "trials.model_provider" in compiled[1]
    assert "tasks.visibility" in compiled[1]
    assert "tasks.visibility" in compiled[2]


@pytest.mark.asyncio
async def test_jobs_target_context_agrees_across_ingested_and_pre_ingest_jobs() -> None:
    """An ingested job and a pre-ingest job with the same model resolve uniformly."""
    job_a, job_b, task_id = uuid4(), uuid4(), uuid4()
    config = {"agents": [{"name": "codex", "model_name": "openai/gpt-6.2-sol"}]}
    session = _session_with_results(
        [_job_row(job_a, task_id), _job_row(job_b, task_id, config=config)],
        _summary_row(
            trial_count=2,
            distinct_jobs=1,
            task_id=task_id,
            task_name="dev-admin/remotion-video-gen",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
        [_task_row(task_id, "dev-admin", "remotion-video-gen")],
        [(job_a,)],
    )

    found = await jobs_target_context(session, VIEWER, [job_a, job_b], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )
    seen_sql = _compile_pg(session.execute.await_args_list[3].args[0])
    assert "SELECT DISTINCT trials.job_id" in seen_sql


@pytest.mark.asyncio
async def test_jobs_target_context_mixed_models_on_one_task() -> None:
    """Runs on one task with different configs keep task identity and clear config."""
    job_a, job_b, task_id = uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_a, task_id), _job_row(job_b, task_id)],
        _summary_row(
            trial_count=2,
            distinct_jobs=2,
            task_id=task_id,
            task_name="org/task",
            agent_name="claude-code",
            agent_distinct=2,
            model_name="anthropic/claude-sonnet-5-5",
            model_distinct=2,
        ),
        [_task_row(task_id, "org", "task")],
    )

    found = await jobs_target_context(session, VIEWER, [job_a, job_b], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="org/task",
        target_agent=None,
        target_model=None,
    )


@pytest.mark.asyncio
async def test_jobs_target_context_uniform_config_across_tasks() -> None:
    """Runs across tasks with one config clear task identity and keep config."""
    job_a, job_b = uuid4(), uuid4()
    task_a, task_b = uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_a, task_a), _job_row(job_b, task_b)],
        _summary_row(
            trial_count=2,
            distinct_jobs=2,
            task_id=task_a,
            task_id_distinct=2,
            task_name="org/task-a",
            task_name_distinct=2,
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
        [_task_row(task_a, "org", "task-a"), _task_row(task_b, "org", "task-b")],
    )

    found = await jobs_target_context(session, VIEWER, [job_a, job_b], [])

    assert found == JobsTargetContext(
        task_id=None,
        task_name=None,
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_falls_back_to_job_submission_before_ingest() -> None:
    """A job with no ingested trials falls back to JobSubmission and Task metadata."""
    job_id, task_id = uuid4(), uuid4()
    config = {"agents": [{"name": "codex", "model_name": "openai/gpt-6.2-sol"}]}
    session = _session_with_results(
        [_job_row(job_id, task_id, config=config)],
        _summary_row(trial_count=0),
        [_task_row(task_id, "dev-admin", "remotion-video-gen")],
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_handles_malformed_pre_ingest_config_fields() -> None:
    """Malformed non-list agents or non-string config fields do not raise or leak."""
    job_id, task_id = uuid4(), uuid4()
    malformed_configs = [
        {"agents": 42},
        {"agents": [{"name": {"nested": "bad"}, "model_name": ["list-bad"]}]},
        {"agents": [{"name": 123, "model_name": True}]},
    ]
    for config in malformed_configs:
        session = _session_with_results(
            [_job_row(job_id, task_id, config=config)],
            _summary_row(trial_count=0),
            [_task_row(task_id, "dev-admin", "remotion-video-gen")],
        )

        found = await jobs_target_context(session, VIEWER, [job_id], [])

        assert found == JobsTargetContext(
            task_id=task_id,
            task_name="dev-admin/remotion-video-gen",
            target_agent=None,
            target_model=None,
        )


@pytest.mark.asyncio
async def test_jobs_target_context_deleted_task_preserves_task_name() -> None:
    """A trial whose task row was deleted keeps task_name with task_id as None."""
    job_id = uuid4()
    session = _session_with_results(
        [_job_row(job_id, None)],
        _summary_row(
            trial_count=1,
            task_id=None,
            task_name="dev-admin/deleted-task",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext(
        task_id=None,
        task_name="dev-admin/deleted-task",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )
    assert session.execute.await_count == 2


@pytest.mark.asyncio
async def test_jobs_target_context_row_scoped_trials_ignore_sibling_jobs() -> None:
    """Row-scoped trial_ids resolve only those trials when all jobs are readable."""
    job_a, job_b, trial_id, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_a, task_id), _job_row(job_b, task_id)],
        _summary_row(
            trial_count=1,
            distinct_trials=1,
            distinct_jobs=1,
            task_id=task_id,
            task_name="org/task",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
        [_task_row(task_id, "org", "task")],
    )

    found = await jobs_target_context(session, VIEWER, [job_a, job_b], [trial_id])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="org/task",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )
    assert session.execute.await_count == 3
    trial_sql = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "trials.trial_id IN" in trial_sql


@pytest.mark.asyncio
async def test_jobs_target_context_resolves_unknown_trial_task_name_from_task() -> None:
    """When SQL nulls `unknown`, visible Task org/name populates task_name."""
    job_id, task_id = uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_id, task_id)],
        _summary_row(
            trial_count=1,
            task_id=task_id,
            task_name=None,
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
        [_task_row(task_id, "dev-admin", "remotion-video-gen")],
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )
    trial_sql = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "trials.task_name =" in trial_sql


@pytest.mark.asyncio
async def test_jobs_target_context_missing_scoped_trial_clears_context() -> None:
    """A missing row-scoped trial prevents remaining rows from claiming uniformity."""
    job_id, present_trial, missing_trial, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_id, task_id)],
        _summary_row(
            trial_count=1,
            distinct_trials=1,
            task_id=task_id,
            task_name="org/task",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
    )

    found = await jobs_target_context(
        session, VIEWER, [job_id], [present_trial, missing_trial]
    )

    assert found == JobsTargetContext()


@pytest.mark.asyncio
async def test_jobs_target_context_hides_private_task_from_non_reader() -> None:
    """A viewer who can read the analysis but not its private task receives nulls."""
    job_id, private_task_id = uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_id, private_task_id)],
        _summary_row(
            trial_count=1,
            hidden_task_trials=1,
            task_id=private_task_id,
            task_name="owner/secret-task",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext()
    trial_sql = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "tasks.visibility" in trial_sql


@pytest.mark.asyncio
async def test_jobs_target_context_hides_private_task_before_ingest() -> None:
    """A pre-ingest job on a private task returns nulls when visible_to hides it."""
    job_id, private_task_id = uuid4(), uuid4()
    config = {"agents": [{"name": "codex", "model_name": "openai/gpt-6.2-sol"}]}
    session = _session_with_results(
        [_job_row(job_id, private_task_id, config=config)],
        _summary_row(trial_count=0),
        [],
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext()


@pytest.mark.asyncio
async def test_jobs_target_context_returns_nulls_for_unreadable_job() -> None:
    """When any targeted job fails readability, all context fields return None."""
    job_a, job_b, task_id = uuid4(), uuid4(), uuid4()
    session = _session_with_results([_job_row(job_a, task_id)])

    found = await jobs_target_context(session, VIEWER, [job_a, job_b], [])

    assert found == JobsTargetContext()
    assert session.execute.await_count == 1
    job_sql = _compile_pg(session.execute.await_args_list[0].args[0])
    assert "job_submissions.submitted_by" in job_sql
    assert "job_submissions.harbor_job_config" in job_sql
    assert "run_group_jobs" in job_sql


@pytest.mark.asyncio
async def test_jobs_target_context_returns_nulls_for_unreadable_trial() -> None:
    """When any targeted trial fails trial_readable_to, all fields return None."""
    job_id, task_id = uuid4(), uuid4()
    session = _session_with_results(
        [_job_row(job_id, task_id)],
        _summary_row(
            trial_count=1,
            unreadable_trials=1,
            task_id=task_id,
            task_name="owner/task",
            agent_name="codex",
            model_name="openai/gpt-6.2-sol",
        ),
    )

    found = await jobs_target_context(session, VIEWER, [job_id], [])

    assert found == JobsTargetContext()
    assert session.execute.await_count == 2
    trial_sql = _compile_pg(session.execute.await_args_list[1].args[0])
    assert "unreadable_trials" in trial_sql
    assert "trials.owner_only" in trial_sql
    assert "trials.submitted_by" in trial_sql


def test_qualified_model_expr_evaluates_provider_prefixes_in_sql() -> None:
    """SQL model qualification preserves namespaced IDs and avoids double prefixing."""
    meta = sa.MetaData()
    trials = sa.Table(
        "t",
        meta,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("model_provider", sa.String),
        sa.Column("model_name", sa.String),
    )
    expr = _qualified_model_expr(trials.c.model_provider, trials.c.model_name)
    engine = sa.create_engine("sqlite:///:memory:")
    meta.create_all(engine)
    rows = [
        {"id": 1, "model_provider": "openai", "model_name": "gpt-6.2-sol"},
        {"id": 2, "model_provider": "openai", "model_name": "openai/gpt-6.2-sol"},
        {
            "id": 3,
            "model_provider": "openrouter",
            "model_name": "deepseek/deepseek-v4-flash",
        },
        {
            "id": 4,
            "model_provider": "openrouter",
            "model_name": "openrouter/deepseek/deepseek-v4-flash",
        },
        {
            "id": 5,
            "model_provider": "together",
            "model_name": "deepseek/deepseek-v4-flash",
        },
        {"id": 6, "model_provider": None, "model_name": "gpt-6.2-sol"},
        {"id": 7, "model_provider": "openai", "model_name": ""},
        {"id": 8, "model_provider": "openai", "model_name": None},
    ]
    with engine.begin() as conn:
        conn.execute(trials.insert(), rows)
        got = dict(conn.execute(sa.select(trials.c.id, expr)).all())
        agg = conn.execute(
            sa.select(
                sa.func.count(expr),
                sa.func.count(sa.distinct(expr)),
            ).where(trials.c.id.in_([3, 5]))
        ).one()

    assert got == {
        1: "openai/gpt-6.2-sol",
        2: "openai/gpt-6.2-sol",
        3: "openrouter/deepseek/deepseek-v4-flash",
        4: "openrouter/deepseek/deepseek-v4-flash",
        5: "together/deepseek/deepseek-v4-flash",
        6: "gpt-6.2-sol",
        7: None,
        8: None,
    }
    assert agg == (2, 2)


@pytest.mark.asyncio
async def test_read_analysis_attaches_jobs_target_context() -> None:
    """read_analysis includes evaluated target fields on jobs analyses, not rounds."""
    analysis_id, job_id, task_id = uuid4(), uuid4(), uuid4()
    row = SimpleNamespace(
        analysis_id=analysis_id,
        target_kind=AnalysisTarget.JOBS,
        round_id=None,
        round_revision=None,
        membership_digest=None,
        group_id=None,
        previous_analysis_id=None,
        baseline_analysis_id=None,
        file_count=9,
        unpacked_bytes=1024,
        producer="run-analysis@0.21.0",
        model="xai/grok-4.7",
        status=AnalysisStatus.READY,
        agent="grok-build",
        error=None,
        input_tokens=None,
        cached_input_tokens=None,
        output_tokens=None,
        submitted_by="dev-admin",
        created_at=datetime(2026, 11, 30, 23, 12, tzinfo=UTC),
    )
    facts = AnalysisFacts(
        job_ids={analysis_id: [job_id]},
        trial_ids={},
        source_ids={},
        current_revisions={},
        stale=frozenset(),
        readable=frozenset({analysis_id}),
        cancellable=frozenset(),
        deletable=frozenset(),
    )
    principal = Principal(user_id="dev-admin", role=Role.ADMIN)
    session = AsyncMock()
    expected = JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )

    with (
        patch(
            "ge_api.routers.analyses._analysis",
            AsyncMock(return_value=(row, facts)),
        ),
        patch("ge_api.routers.analyses._author", AsyncMock(return_value="Dave")),
        patch(
            "ge_api.routers.analyses.jobs_target_context",
            AsyncMock(return_value=expected),
        ) as mocked_context,
    ):
        detail = await read_analysis(principal, session, MagicMock(), analysis_id)

    mocked_context.assert_awaited_once_with(session, principal, [job_id], [])
    assert detail.task_id == task_id
    assert detail.task_name == "dev-admin/remotion-video-gen"
    assert detail.target_agent == "codex"
    assert detail.target_model == "openai/gpt-6.2-sol"
    assert detail.model == "xai/grok-4.7"
