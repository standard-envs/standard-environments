"""DB-free unit and compiled-SQL predicate tests for agent execution receipts."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services.agent_receipts import (
    EARLIER_RECEIPT_TEXT,
    UNPLACED_REASONS,
    agent_receipt_lineage,
    agent_spent_sql,
    counted_receipt_sql,
    replaced_by_retry,
    replaces_its_ancestors,
    split_receipts,
    superseded_agent_jobs,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY


def _compile(
    statement: Select[Any] | sa.ColumnElement[Any],
) -> tuple[str, dict[str, Any]]:
    """Compile a SQL expression or statement with PostgreSQL dialect."""
    compiled = statement.compile(dialect=postgresql.dialect())
    return " ".join(str(compiled).split()), dict(compiled.params)


def test_split_receipts_and_counted_receipt_sql_match_root_trial() -> None:
    """Root receipts stay counted, earlier non-null ids separate, nulls drop."""
    receipts: list[dict[str, Any]] = [
        {"receipt_trial_id": "t-root", "cost": 1.0},
        {"receipt_trial_id": "t-retry-1", "cost": 0.5},
        {"receipt_trial_id": None, "cost": 0.0},
        {"cost": 0.0},
    ]
    counted, earlier = split_receipts(receipts, "t-root")
    assert counted == [{"receipt_trial_id": "t-root", "cost": 1.0}]
    assert earlier == {"t-retry-1"}

    table = sa.table(
        "receipts",
        sa.column("receipt_trial_id"),
        sa.column("root_trial_id"),
    )
    sql, _ = _compile(counted_receipt_sql(table))
    assert sql == "receipts.receipt_trial_id = receipts.root_trial_id"
    assert "root_trial_id" in EARLIER_RECEIPT_TEXT


def test_agent_spent_sql_checks_jsonpath_and_all_usage_columns() -> None:
    """agent_spent_sql accepts agent timestamps, trajectories, tokens, or cost."""
    sql, params = _compile(agent_spent_sql(Trial))
    assert "jsonb_path_exists(trials.harbor_payload" in sql
    jsonpath = next(
        v for v in params.values() if isinstance(v, str) and "agent_execution" in v
    )
    assert f"@.{RETAINED_METRICS_KEY}.observed_trajectories > 0" in jsonpath
    assert "@.step_results[*].agent_execution.started_at != null" in jsonpath
    for col in ("n_input_tokens", "n_output_tokens", "n_cache_tokens", "cost_usd"):
        assert f"trials.{col} IS NOT NULL" in sql


def test_replaces_its_ancestors_and_replaced_by_retry_closure_predicates() -> None:
    """Supersession requires succeeded non-regrade retries and skips live slot runs."""
    rule_sql, rule_params = _compile(replaces_its_ancestors(JobSubmission))
    assert "job_submissions.status =" in rule_sql
    assert "job_submissions.retry_of_trial_id IS NULL" in rule_sql
    assert "succeeded" in rule_params.values()

    assert superseded_agent_jobs() is superseded_agent_jobs()

    retry_sql, _ = _compile(replaced_by_retry())
    assert "WITH RECURSIVE superseded_agent_jobs" in retry_sql
    assert "coalesce(superseding_retry.retry_of_job_id" in retry_sql
    assert "coalesce(superseded_parent.retry_of_job_id" in retry_sql
    assert "coalesce((SELECT regraded_trial.job_id" in retry_sql
    assert "run_group_attempt_executions.attempt_number >" in retry_sql
    assert "run_group_attempt_current_executions.job_id =" in retry_sql
    assert "EXISTS (SELECT * FROM trials WHERE trials.job_id =" in retry_sql
    assert "SELECT DISTINCT superseded_agent_jobs.job_id" in retry_sql
    assert "regraded_trial.trial_id = job_submissions.retry_of_trial_id" in retry_sql


def test_agent_receipt_lineage_enforces_placement_and_trial_guards() -> None:
    """Lineage CTE filters unplaced jobs, multi-trial ambiguity, and zero spend."""
    root_jobs = sa.table(
        "root_jobs",
        sa.column("root_trial_id"),
        sa.column("root_job_id"),
    ).alias("root_jobs")
    receipts_cte, lineage_cte = agent_receipt_lineage(root_jobs)
    sql, params = _compile(sa.select(receipts_cte).add_cte(lineage_cte))

    assert "WITH RECURSIVE agent_retry_lineage" in sql
    assert "distinct_agent_receipt_jobs" in sql
    assert "receipt_task_trial_counts" in sql
    assert "task_agent_receipts" in sql

    assert "agent_receipt_job.started_at IS NOT NULL" in sql
    assert "agent_receipt_job.failure_stage IS DISTINCT FROM" in sql
    assert "agent_receipt_job.failure_reason IS NULL" in sql
    assert "agent_receipt_job.failure_reason NOT IN" in sql
    assert UNPLACED_REASONS in params.values()

    assert "root_task_trial_count.trial_count =" in sql
    assert "receipt_task_trial_count.trial_count =" in sql
    assert (
        "agent_receipt.trial_id IS NULL"
        " OR agent_receipt.trial_id = receipt_root.trial_id"
        " OR jsonb_path_exists(agent_receipt.harbor_payload"
    ) in sql
