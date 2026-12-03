"""DB-free unit and SQL-predicate tests for task_access visibility and execution."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import ColumnElement, operators
from sqlalchemy.sql.elements import BooleanClauseList

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services.task_access import (
    benchmark_grant,
    is_published,
    may_run_task,
    public_benchmark,
    public_member,
    returned_fork,
    runnable_to,
    shared_task,
    unapproved_origin,
    visible_to,
)
from ge_core.models.task import SHARE_SCOPED, TaskProvenance
from ge_core.ports.identity import Principal, Role


def _compile(clause: ColumnElement[Any]) -> str:
    """Compile a SQLAlchemy boolean expression with PostgreSQL literal binds."""
    compiled = clause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def test_benchmark_grant_public_benchmark_and_is_published_predicates() -> None:
    """Grant and benchmark predicates enforce edit flag, archive, and deletion state."""
    principal = Principal(user_id="viewer-1", role=Role.CONTRIBUTOR)
    bench_id = uuid4()

    read_sql = _compile(benchmark_grant(principal, bench_id, edit=False))
    edit_sql = _compile(benchmark_grant(principal, bench_id, edit=True))
    assert "custom_benchmark_shares.benchmark_id =" in read_sql
    assert "custom_benchmark_shares.user_id =" in read_sql
    assert "custom_benchmark_shares.can_edit IS true" not in read_sql
    assert "custom_benchmark_shares.can_edit IS true" in edit_sql
    assert str(bench_id) in read_sql
    assert "viewer-1" in read_sql

    pub_sql = _compile(public_benchmark())
    assert "custom_benchmarks.visibility = 'public'" in pub_sql
    assert "custom_benchmarks.archived_at IS NULL" in pub_sql
    assert "custom_benchmarks.deletion_started_at IS NULL" in pub_sql

    assert is_published(CustomBenchmark(visibility="public")) is True
    assert is_published(CustomBenchmark(visibility="private")) is False


def test_unapproved_origin_returned_fork_and_public_member_predicates() -> None:
    """Origin approval, returned forks, and public members bind expected joins."""
    task_id = uuid4()
    origin_sql = _compile(unapproved_origin(task_id))
    assert ".task_id =" in origin_sql
    assert ".generated_origin = 'unapproved'" in origin_sql
    assert str(task_id) in origin_sql

    fork_sql = _compile(returned_fork())
    assert "task_run_returns.fork_task_id = tasks.task_id" in fork_sql
    assert "task_run_returns.parent_task_id =" in fork_sql
    assert ".visibility = 'benchmark'" in fork_sql

    member_sql = _compile(public_member())
    assert "custom_benchmark_tasks.task_id" in member_sql
    assert "custom_benchmarks.benchmark_id = custom_benchmark_tasks.benchmark_id" in (
        member_sql
    )
    assert (
        "custom_benchmarks.visibility = 'public' "
        "AND custom_benchmarks.archived_at IS NULL "
        "AND custom_benchmarks.deletion_started_at IS NULL"
    ) in member_sql
    assert (
        "AND NOT (EXISTS (SELECT 1 FROM tasks AS tasks_1 "
        "WHERE tasks_1.task_id = custom_benchmark_tasks.task_id "
        "AND tasks_1.generated_origin = 'unapproved'))"
    ) in member_sql


def test_shared_task_enforces_contributor_or_admin_authority_for_edits() -> None:
    """Lab viewers cannot obtain edit grants while contributors can on live suites."""
    lab_user = Principal(user_id="lab-1", role=Role.LAB)
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)

    denied_sql = _compile(shared_task(lab_user, edit=True))
    assert denied_sql == "false"

    read_sql = _compile(shared_task(lab_user, edit=False))
    assert "custom_benchmark_shares.can_edit IS true" not in read_sql
    assert "custom_benchmarks.archived_at IS NULL" not in read_sql

    edit_sql = _compile(shared_task(contrib, edit=True))
    assert "custom_benchmarks.archived_at IS NULL" in edit_sql
    assert "custom_benchmarks.deletion_started_at IS NULL" in edit_sql
    assert "custom_benchmark_shares.can_edit IS true" in edit_sql


def test_may_run_task_checks_author_admin_or_benchmark_reference() -> None:
    """Execution allows admins, the author, and imported benchmark references."""
    admin = Principal(user_id="op-1", role=Role.ADMIN)
    author = Principal(user_id="author-1", role=Role.CONTRIBUTOR)
    stranger = Principal(user_id="other-1", role=Role.CONTRIBUTOR)

    private_task = Task(
        contributor_id="author-1", provenance=TaskProvenance.CONTRIBUTED
    )
    imported_ref = Task(
        contributor_id="author-1", provenance=TaskProvenance.BENCHMARK_REFERENCE
    )

    assert may_run_task(admin, private_task) is True
    assert may_run_task(author, private_task) is True
    assert may_run_task(stranger, private_task) is False
    assert may_run_task(stranger, imported_ref) is True


def test_visible_to_and_runnable_to_cover_anonymous_admin_and_contributor() -> None:
    """Role, anonymous benchmark scope, and edit vs read rules compile accurately."""
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    bench_id = uuid4()

    with pytest.raises(ValueError, match="identity-free audience"):
        visible_to(contrib, benchmark_id=bench_id)

    anon_curated_sql = _compile(visible_to(None))
    assert anon_curated_sql == "tasks.visibility = 'benchmark'"

    anon_bench_clause = visible_to(None, benchmark_id=bench_id)
    assert isinstance(anon_bench_clause, BooleanClauseList)
    assert anon_bench_clause.operator is operators.or_
    anon_branches = [_compile(part) for part in anon_bench_clause.clauses]
    assert len(anon_branches) == 5
    assert "true" not in anon_branches
    anon_bench_sql = _compile(anon_bench_clause)
    assert "tasks.visibility = 'benchmark'" in anon_branches
    assert "tasks.visibility = 'listed' AND tasks.state = 'accepted'" in anon_branches
    assert "custom_benchmarks.benchmark_id =" in anon_bench_sql
    assert str(bench_id) in anon_bench_sql
    assert "NOT (custom_benchmarks.visibility = 'public'" in anon_bench_sql
    assert any(
        "task_run_returns.fork_task_id = tasks.task_id" in branch
        for branch in anon_branches
    )

    admin_sql = _compile(visible_to(Principal(user_id="op", role=Role.ADMIN)))
    assert admin_sql == "true"

    read_clause = visible_to(contrib)
    run_clause = runnable_to(contrib)
    assert isinstance(read_clause, BooleanClauseList)
    assert read_clause.operator is operators.or_
    assert isinstance(run_clause, BooleanClauseList)
    assert run_clause.operator is operators.or_

    read_branches = [_compile(part) for part in read_clause.clauses]
    run_branches = [_compile(part) for part in run_clause.clauses]
    assert len(read_branches) == 7
    assert len(run_branches) == 6
    assert "true" not in read_branches
    assert "true" not in run_branches
    scoped = ", ".join(f"'{value}'" for value in sorted(SHARE_SCOPED))
    for branch_list in (read_branches, run_branches):
        assert "tasks.contributor_id = 'contrib-1'" in branch_list
        assert "tasks.visibility = 'benchmark'" in branch_list
        assert "tasks.visibility = 'listed' AND tasks.state = 'accepted'" in branch_list
        assert any(
            f"tasks.visibility IN ({scoped}) AND (EXISTS (" in b
            and "task_shares.user_id = 'contrib-1'" in b
            for b in branch_list
        )
        assert any("custom_benchmarks.visibility = 'public'" in b for b in branch_list)

    assert any(
        "custom_benchmark_shares.user_id = 'contrib-1'" in branch
        and "custom_benchmark_shares.can_edit IS true" not in branch
        for branch in read_branches
    )
    assert any(
        "task_run_returns.fork_task_id = tasks.task_id" in branch
        for branch in read_branches
    )

    assert any(
        "custom_benchmark_shares.user_id = 'contrib-1'" in branch
        and "custom_benchmark_shares.can_edit IS true" in branch
        and "custom_benchmarks.archived_at IS NULL" in branch
        for branch in run_branches
    )
    assert not any("task_run_returns" in branch for branch in run_branches)
