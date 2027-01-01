"""DB-free unit and compiled-SQL predicate tests for agent execution receipts."""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select, operators
from sqlalchemy.sql.elements import BooleanClauseList

from ge_api.db.tables import JobSubmission, Trial
from ge_api.services import analyze_queries
from ge_api.services.agent_receipts import (
    EARLIER_RECEIPT_TEXT,
    UNPLACED_REASONS,
    agent_receipt_lineage,
    agent_spent_sql,
    counted_receipt_sql,
    replaced_by_retry,
    replaces_its_ancestors,
    split_receipts,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY


def _compile(
    statement: Select[Any] | sa.ColumnElement[Any],
    *,
    literal_binds: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Compile a SQL expression or statement with PostgreSQL dialect."""
    compiled = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": literal_binds},
    )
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
    assert (
        " ".join(EARLIER_RECEIPT_TEXT.split())
        == "CAST(e->>'receipt_trial_id' AS uuid) <> c.root_trial_id"
    )
    retried_sql = " ".join(analyze_queries.RETRIED.split())
    assert f"AND {EARLIER_RECEIPT_TEXT} UNION " in retried_sql
    assert "CROSS JOIN LATERAL jsonb_array_elements(" in retried_sql
    assert "CAST(e->>'receipt_trial_id' AS uuid) AS receipt" in retried_sql


def test_agent_spent_sql_checks_jsonpath_and_all_usage_columns() -> None:
    """agent_spent_sql ORs agent timestamps, trajectories, tokens, and cost."""
    clause = agent_spent_sql(Trial)
    assert isinstance(clause, BooleanClauseList)
    assert clause.operator is operators.or_
    sql, params = _compile(clause)
    branches = [_compile(part)[0] for part in clause.clauses]
    assert len(branches) == 5
    json_branches = [b for b in branches if b.startswith("jsonb_path_exists(")]
    assert len(json_branches) == 1
    assert "jsonb_path_exists(trials.harbor_payload" in json_branches[0]
    jsonpath = next(
        v for v in params.values() if isinstance(v, str) and "agent_execution" in v
    )
    assert f"@.{RETAINED_METRICS_KEY}.observed_trajectories > 0" in jsonpath
    assert "@.step_results[*].agent_execution.started_at != null" in jsonpath
    expected_cols = ("n_input_tokens", "n_output_tokens", "n_cache_tokens", "cost_usd")
    assert set(branches) - set(json_branches) == {
        f"trials.{col} IS NOT NULL" for col in expected_cols
    }
    assert sql.count(" OR ") == 4
    assert " AND " not in sql


def test_replaces_its_ancestors_and_replaced_by_retry_closure_predicates() -> None:
    """Supersession requires succeeded non-regrade retries and emits one shared CTE."""
    rule = replaces_its_ancestors(JobSubmission)
    assert isinstance(rule, BooleanClauseList)
    assert rule.operator is operators.and_
    assert len(rule.clauses) == 2
    rule_sql, rule_params = _compile(rule)
    assert "job_submissions.status =" in rule_sql
    assert " AND " in rule_sql
    assert " OR " not in rule_sql
    assert "job_submissions.retry_of_trial_id IS NULL" in rule_sql
    assert "succeeded" in rule_params.values()

    retry_sql, _ = _compile(
        sa.select(JobSubmission.job_id).where(
            sa.and_(replaced_by_retry(), replaced_by_retry())
        )
    )
    assert retry_sql.count("WITH RECURSIVE superseded_agent_jobs") == 1
    assert ".retry_of_job_id" in retry_sql
    assert "regraded_trial.trial_id = job_submissions.retry_of_trial_id" in retry_sql
    assert "run_group_attempt_executions.attempt_number >" in retry_sql
    assert "run_group_attempt_current_executions.job_id =" in retry_sql
    assert "EXISTS (SELECT trials.job_id FROM trials WHERE trials.job_id =" in retry_sql
    membership_clause = (
        "coalesce((SELECT regraded_trial.job_id FROM trials AS regraded_trial "
        "WHERE regraded_trial.trial_id = job_submissions.retry_of_trial_id), "
        "job_submissions.job_id) "
        "IN (SELECT DISTINCT superseded_agent_jobs.job_id "
        "FROM superseded_agent_jobs)"
    )
    assert f"WHERE {membership_clause} AND {membership_clause}" in retry_sql
    assert "NOT IN" not in retry_sql


def test_agent_receipt_lineage_enforces_placement_and_trial_guards() -> None:
    """Lineage CTE filters unplaced jobs, multi-trial ambiguity, and zero spend."""
    root_jobs = sa.table(
        "root_jobs",
        sa.column("root_trial_id"),
        sa.column("root_job_id"),
    ).alias("root_jobs")
    receipts_cte, lineage_cte = agent_receipt_lineage(root_jobs)
    sql, _ = _compile(
        sa.select(receipts_cte).add_cte(lineage_cte),
        literal_binds=True,
    )

    assert "WITH RECURSIVE agent_retry_lineage" in sql
    assert "distinct_agent_receipt_jobs" in sql
    assert "receipt_task_trial_counts" in sql
    assert "task_agent_receipts" in sql

    unplaced = ", ".join(f"'{reason}'" for reason in UNPLACED_REASONS)
    placement_where = sql.split("distinct_agent_receipt_jobs AS (", 1)[1].split(
        "), receipt_task_trial_counts AS (", 1
    )[0]
    assert placement_where.endswith(
        " WHERE "
        "agent_receipt_job.started_at IS NOT NULL "
        "AND (agent_receipt_job.failure_stage IS DISTINCT FROM 'agent' "
        "OR agent_receipt_job.failure_reason IS NULL "
        f"OR (agent_receipt_job.failure_reason NOT IN ({unplaced}))) "
        "OR (EXISTS (SELECT * FROM trials "
        "WHERE trials.job_id = agent_receipt_job.job_id))"
    )

    assert (
        "agent_receipt.job_id != receipt_root.job_id "
        "AND root_task_trial_count.trial_count = 1 "
        "AND receipt_task_trial_count.trial_count = 1"
    ) in sql
    assert (
        "agent_receipt.trial_id IS NULL"
        " OR agent_receipt.trial_id = receipt_root.trial_id"
        " OR jsonb_path_exists(agent_receipt.harbor_payload"
    ) in sql
