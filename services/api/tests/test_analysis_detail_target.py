"""Unit tests for jobs-targeted analysis context on AnalysisDetailRead."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import AnalysisTarget
from ge_api.routers.analyses import read_analysis
from ge_api.services.analyses import (
    AnalysisFacts,
    JobsTargetContext,
    jobs_target_context,
)
from ge_core.ports.identity import Principal, Role


def _session_with_results(*results: list[tuple]) -> AsyncMock:
    """Build a mocked AsyncSession whose execute calls yield *results* in order."""
    session = AsyncMock()
    session.execute.side_effect = [
        MagicMock(all=MagicMock(return_value=rows)) for rows in results
    ]
    return session


@pytest.mark.asyncio
async def test_jobs_target_context_single_trial() -> None:
    """A single-job trial populates task id, task name, evaluated agent and model."""
    trial_id, job_id, task_id = uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [
            (
                trial_id,
                job_id,
                task_id,
                "dev-admin/remotion-video-gen",
                "codex",
                "gpt-6.2-sol",
            )
        ]
    )

    found = await jobs_target_context(session, [job_id], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_mixed_models_on_one_task() -> None:
    """Runs on one task with different configs keep task identity and clear config."""
    job_a, job_b, task_id = uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [
            (uuid4(), job_a, task_id, "org/task", "codex", "gpt-6.2-sol"),
            (uuid4(), job_b, task_id, "org/task", "claude-code", "claude-sonnet-5-5"),
        ]
    )

    found = await jobs_target_context(session, [job_a, job_b], [])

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
    session = _session_with_results(
        [
            (uuid4(), job_a, uuid4(), "org/task-a", "codex", "gpt-6.2-sol"),
            (uuid4(), job_b, uuid4(), "org/task-b", "codex", "gpt-6.2-sol"),
        ]
    )

    found = await jobs_target_context(session, [job_a, job_b], [])

    assert found == JobsTargetContext(
        task_id=None,
        task_name=None,
        target_agent="codex",
        target_model="gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_falls_back_to_job_submission_before_ingest() -> None:
    """A job with no ingested trials falls back to JobSubmission and Task metadata."""
    job_id, task_id = uuid4(), uuid4()
    config = {"agents": [{"name": "codex", "model_name": "openai/gpt-6.2-sol"}]}
    session = _session_with_results(
        [],
        [(job_id, task_id, "dev-admin", "remotion-video-gen", config)],
    )

    found = await jobs_target_context(session, [job_id], [])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="dev-admin/remotion-video-gen",
        target_agent="codex",
        target_model="openai/gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_deleted_task_preserves_task_name() -> None:
    """A trial whose task row was deleted keeps task_name with task_id as None."""
    job_id = uuid4()
    session = _session_with_results(
        [(uuid4(), job_id, None, "dev-admin/deleted-task", "codex", "gpt-6.2-sol")]
    )

    found = await jobs_target_context(session, [job_id], [])

    assert found == JobsTargetContext(
        task_id=None,
        task_name="dev-admin/deleted-task",
        target_agent="codex",
        target_model="gpt-6.2-sol",
    )


@pytest.mark.asyncio
async def test_jobs_target_context_row_scoped_trials_do_not_fallback() -> None:
    """Row-scoped trial_ids query only those trials without a fallback read."""
    job_id, trial_id, task_id = uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [(trial_id, job_id, task_id, "org/task", "codex", "gpt-6.2-sol")]
    )

    found = await jobs_target_context(session, [job_id, uuid4()], [trial_id])

    assert found == JobsTargetContext(
        task_id=task_id,
        task_name="org/task",
        target_agent="codex",
        target_model="gpt-6.2-sol",
    )
    assert session.execute.await_count == 1


@pytest.mark.asyncio
async def test_jobs_target_context_missing_scoped_trial_clears_context() -> None:
    """A missing row-scoped trial prevents remaining rows from claiming uniformity."""
    job_id, present_trial, missing_trial, task_id = uuid4(), uuid4(), uuid4(), uuid4()
    session = _session_with_results(
        [(present_trial, job_id, task_id, "org/task", "codex", "gpt-6.2-sol")]
    )

    found = await jobs_target_context(session, [job_id], [present_trial, missing_trial])

    assert found == JobsTargetContext()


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
        target_model="gpt-6.2-sol",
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
        ),
    ):
        detail = await read_analysis(principal, session, MagicMock(), analysis_id)

    assert detail.task_id == task_id
    assert detail.task_name == "dev-admin/remotion-video-gen"
    assert detail.target_agent == "codex"
    assert detail.target_model == "gpt-6.2-sol"
    assert detail.model == "xai/grok-4.7"
