"""Unit tests for `read_trial_summaries` direct fast path and scoped fallback."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import runs
from ge_api.services.public_benchmarks import STRANGER
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin-1", role=Role.ADMIN)
NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _sql(statement: Any) -> str:
    """Compile *statement* to PostgreSQL SQL text with bound scalars inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _summary_row(trial_id: UUID | None, **overrides: Any) -> SimpleNamespace:
    """Build one projected row matching `_trial_summary_columns`."""
    fields: dict[str, Any] = {
        "trial_id": trial_id,
        "started_at": NOW,
        "finished_at": NOW,
        "agent_name": "codex",
        "agent_version": "0.1.0",
        "model_name": "gpt-6",
        "cost_usd": 0.42,
        "n_input_tokens": 1200,
        "n_cache_tokens": 300,
        "n_output_tokens": 400,
        "metrics": None,
        "efforts": ["high"],
        "kwargs": None,
        "configured_effort": "high",
        "evaluation_config_digest": "sha256:" + "a" * 64,
        "imported_history": None,
        "retry_of_trial_id": None,
        "status": RunStatus.SUCCEEDED,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.asyncio
async def test_empty_batch_skips_database() -> None:
    """An empty trial batch returns an empty map without querying the session."""
    session = AsyncMock()
    assert await runs.read_trial_summaries(session, [], CONTRIBUTOR) == {}
    session.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [ADMIN, None])
async def test_admin_and_anonymous_stay_on_original_single_statement(
    principal: Principal | None,
) -> None:
    """Admin and visitor calls stay on the original single-statement query."""
    tid = uuid4()
    session = AsyncMock()
    session.execute.return_value = [_summary_row(tid)]

    out = await runs.read_trial_summaries(session, [tid], principal)

    assert set(out) == {tid}
    assert session.execute.call_count == 1
    sql = _sql(session.execute.call_args.args[0])
    assert "LEFT OUTER JOIN trials" not in sql
    assert "candidate_summary_jobs" not in sql
    assert "run_group_jobs" not in sql
    assert "grading_purpose" in sql
    if principal is None:
        assert "visibility = 'benchmark'" in sql
    else:
        assert "harbor_job_config ->> 'owner_only'" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("principal", [CONTRIBUTOR, STRANGER])
async def test_contributor_fast_path_sql_shape_aliases_and_guards(
    principal: Principal,
) -> None:
    """Non-admin reads use direct grants with privacy/authority guards, no recursion."""
    tid = uuid4()
    session = AsyncMock()
    session.execute.return_value = [_summary_row(tid)]

    out = await runs.read_trial_summaries(session, [tid], principal)

    assert set(out) == {tid}
    assert session.execute.call_count == 1
    sql = _sql(session.execute.call_args.args[0])
    direct_join_pat = (
        r"LEFT OUTER JOIN trials ON trials\.trial_id = (\w+)\.trial_id "
        r"AND \1\.permitted"
    )
    assert re.search(direct_join_pat, sql) is not None
    assert "run_group_jobs" in sql
    assert "run_groups" in sql
    assert "run_group_jobs.job_id = trials.job_id" in sql
    # Actual `shared_group` protection: private group, benchmark grant/publication,
    # and unapproved generated-task checks (rejects replacing `shared_group` with true).
    assert "run_groups.owner_only IS true" in sql
    assert "run_group_task_revisions.group_id = run_groups.group_id" in sql
    assert "custom_benchmarks.benchmark_id = run_groups.custom_benchmark_id" in sql
    assert (
        "custom_benchmark_shares.benchmark_id = custom_benchmarks.benchmark_id" in sql
    )
    assert f"custom_benchmark_shares.user_id = '{principal.user_id}'" in sql
    assert "custom_benchmarks.visibility = 'public'" in sql
    assert "custom_benchmarks.archived_at IS NULL" in sql
    assert "custom_benchmarks.deletion_started_at IS NULL" in sql
    assert "run_group_tasks.group_id = run_groups.group_id" in sql
    assert "generated_origin = 'unapproved'" in sql
    assert "WITH RECURSIVE" not in sql
    assert "group_runs" not in sql
    # Real canonical privacy, purge, kind, authority, and task-mismatch guards.
    assert "kind = 'harbor_run'" in sql
    assert "purged_at IS NULL" in sql
    assert "trials.owner_only IS false" in sql
    assert "harbor_job_config ->> 'owner_only'" in sql
    assert "skill_overlay" in sql
    assert "grading_purpose" in sql
    assert "retry_of_trial_id" in sql
    # Task-mismatch guard and distinct aliases for inner filter, outer projection,
    # and unaliased inner evidence subquery (`FROM job_submissions `).
    inner_pat = (
        r"JOIN job_submissions AS (job_submissions_\d+) ON \1\.job_id = trials\.job_id"
    )
    outer_pat = (
        r"LEFT OUTER JOIN job_submissions AS (job_submissions_\d+) "
        r"ON \1\.job_id = trials\.job_id"
    )
    inner_match = re.search(inner_pat, sql)
    outer_match = re.search(outer_pat, sql)
    assert inner_match is not None
    assert outer_match is not None
    inner_alias, outer_alias = inner_match.group(1), outer_match.group(1)
    assert inner_alias != outer_alias
    assert f"{inner_alias}.task_id = trials.task_id" in sql
    assert f"{inner_alias}.kind = 'harbor_run'" in sql
    assert f"{inner_alias}.purged_at IS NULL" in sql
    assert "FROM job_submissions " in sql
    # Shared measured-cost authority preserved in projection.
    assert "cost_measurement_source = 'atif_final_metrics'" in sql


@pytest.mark.asyncio
async def test_no_eligible_rows_returns_empty_without_fallback() -> None:
    """When no requested trial passes authority/privacy/kind/purge, no fallback runs."""
    session = AsyncMock()
    session.execute.return_value = []

    out = await runs.read_trial_summaries(session, [uuid4(), uuid4()], CONTRIBUTOR)

    assert out == {}
    assert session.execute.call_count == 1


@pytest.mark.asyncio
async def test_fast_path_decodes_absent_usage_and_full_usage_without_fallback() -> None:
    """Permitted rows decode absent usage and recorded usage in one query."""
    tid_full, tid_absent = uuid4(), uuid4()
    session = AsyncMock()
    session.execute.return_value = [
        _summary_row(tid_full, cost_usd=0.0, n_input_tokens=500, n_output_tokens=100),
        _summary_row(
            tid_absent,
            started_at=None,
            finished_at=None,
            agent_version=None,
            model_name=None,
            cost_usd=None,
            n_input_tokens=None,
            n_cache_tokens=None,
            n_output_tokens=None,
            metrics=None,
            efforts=None,
            kwargs=None,
            configured_effort=None,
            evaluation_config_digest=None,
        ),
    ]

    out = await runs.read_trial_summaries(session, [tid_full, tid_absent], CONTRIBUTOR)

    assert session.execute.call_count == 1
    assert out[tid_full].cost_usd == 0.0
    assert out[tid_full].reasoning_efforts == ["high"]
    assert out[tid_absent].cost_usd is None
    assert out[tid_absent].n_input_tokens is None
    assert out[tid_absent].reasoning_efforts == ["provider_default"]
    assert out[tid_absent].retained_metrics is None


@pytest.mark.asyncio
async def test_partial_with_null_discards_first_read_entirely_on_withdrawal() -> None:
    """Any NULL sentinel discards Stage 1 and runs whole-batch scoped fallback."""
    tid_withdrawn, tid_org = uuid4(), uuid4()
    session = AsyncMock()
    # Stage 1 saw tid_withdrawn permitted and tid_org unresolved (trial_id=None);
    # by Stage 2 fallback, tid_withdrawn was withdrawn and only tid_org returns.
    session.execute.side_effect = [
        [_summary_row(tid_withdrawn), _summary_row(None)],
        [_summary_row(tid_org, cost_usd=1.25)],
    ]

    out = await runs.read_trial_summaries(
        session, [tid_withdrawn, tid_org], CONTRIBUTOR
    )

    assert session.execute.call_count == 2
    assert set(out) == {tid_org}
    assert tid_withdrawn not in out
    assert out[tid_org].cost_usd == 1.25

    stage1_sql = _sql(session.execute.call_args_list[0].args[0])
    stage2_sql = _sql(session.execute.call_args_list[1].args[0])
    direct_join_pat = (
        r"LEFT OUTER JOIN trials ON trials\.trial_id = (\w+)\.trial_id "
        r"AND \1\.permitted"
    )
    assert re.search(direct_join_pat, stage1_sql) is not None
    assert "WITH RECURSIVE" not in stage1_sql
    # Stage 2 runs whole-batch scoped fallback with authority, privacy, lineage, org.
    assert "AS permitted" not in stage2_sql
    assert "candidate_summary_jobs" in stage2_sql
    assert "WITH RECURSIVE" in stage2_sql
    assert "group_runs" in stage2_sql
    assert "grading_purpose" in stage2_sql
    assert "harbor_job_config ->> 'owner_only'" in stage2_sql
    # Both requested IDs stay in the whole-batch fallback (no partial fallback).
    assert str(tid_withdrawn) in stage2_sql or tid_withdrawn.hex in stage2_sql
    assert str(tid_org) in stage2_sql or tid_org.hex in stage2_sql


@pytest.mark.asyncio
async def test_all_unresolved_unauthorized_returns_empty_after_scoped_fallback() -> (
    None
):
    """An unresolved unauthorized trial triggers scoped fallback and returns empty."""
    tid_unauth = uuid4()
    session = AsyncMock()
    session.execute.side_effect = [[_summary_row(None)], []]

    out = await runs.read_trial_summaries(session, [tid_unauth], CONTRIBUTOR)

    assert out == {}
    assert session.execute.call_count == 2
    stage2_sql = _sql(session.execute.call_args_list[1].args[0])
    assert "candidate_summary_jobs" in stage2_sql
    assert "grading_purpose" in stage2_sql
