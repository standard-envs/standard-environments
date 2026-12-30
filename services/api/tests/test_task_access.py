"""DB-free unit and SQL-predicate tests for task_access visibility and execution."""

from __future__ import annotations

import operator
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import ColumnElement, operators
from sqlalchemy.sql.elements import BooleanClauseList
from sqlglot.executor import execute
from sqlglot.executor.python import ENV

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services.task_access import (
    benchmark_grant,
    is_published,
    may_run_task,
    member_task,
    public_benchmark,
    public_member,
    returned_fork,
    runnable_to,
    shared_task,
    unapproved_origin,
    visible_to,
)
from ge_api.services.task_capabilities import read_task_capabilities
from ge_core.models.task import SHARE_SCOPED, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role


def _compile(clause: ColumnElement[Any]) -> str:
    """Compile a SQLAlchemy boolean expression with PostgreSQL literal binds."""
    compiled = clause.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


@pytest.mark.parametrize("member", [True, False])
def test_null_organization_cannot_hide_a_denied_task_from_negation(
    member: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Membership is false for unfiled tasks even with an unrelated shared team."""
    viewer = Principal(user_id="reader", role=Role.CONTRIBUTOR)
    org = str(uuid4())
    monkeypatch.setitem(ENV, "NULLSAFENEQ", operator.ne)
    ids = [str(uuid4()) for _ in range(4)]
    query = sa.select(Task.task_id, member_task(viewer))
    rows = execute(
        str(
            query.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ),
        dialect="postgres",
        tables={
            "tasks": [
                {"task_id": ids[i], "organization_id": team, "generated_origin": origin}
                for i, (team, origin) in enumerate(
                    [
                        (None, None),
                        (org, None),
                        (org, "unapproved"),
                        (str(uuid4()), None),
                    ]
                )
            ],
            "organization_members": [
                {"organization_id": org, "user_id": "reader" if member else "other"}
            ],
            "organizations": [{"organization_id": org, "kind": "shared"}],
        },
    ).rows
    assert dict(rows) == {ids[0]: False, ids[1]: member, ids[2]: False, ids[3]: False}


def test_benchmark_grant_public_benchmark_and_is_published_predicates() -> None:
    """Grant and benchmark predicates enforce edit flag, archive, and deletion state."""
    principal = Principal(user_id="viewer-1", role=Role.CONTRIBUTOR)
    bench_id = uuid4()

    read_sql = _compile(benchmark_grant(principal, bench_id, edit=False))
    edit_sql = _compile(benchmark_grant(principal, bench_id, edit=True))
    base_grant = (
        "SELECT 1 FROM custom_benchmark_shares "
        f"WHERE custom_benchmark_shares.benchmark_id = '{bench_id}' "
        "AND custom_benchmark_shares.user_id = 'viewer-1'"
    )
    assert read_sql == f"EXISTS ({base_grant})"
    assert edit_sql == (
        f"EXISTS ({base_grant} AND custom_benchmark_shares.can_edit IS true)"
    )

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
    assert member_sql.startswith(
        "tasks.task_id IN (SELECT custom_benchmark_tasks.task_id "
    )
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


async def test_read_task_capabilities_projects_gate_spend_separately() -> None:
    """Execution access does not grant the gate; may_run_task decides can_run_gate."""

    session = AsyncMock()
    session.scalar.return_value = True
    author = Principal(user_id="author-1", role=Role.CONTRIBUTOR)
    other = Principal(user_id="other-1", role=Role.CONTRIBUTOR)
    admin = Principal(user_id="op-1", role=Role.ADMIN)
    private_shared = Task(
        contributor_id="author-1",
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=TaskVisibility.BENCHMARK,
    )
    imported_ref = Task(
        contributor_id="author-1",
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        visibility=TaskVisibility.BENCHMARK,
    )

    non_author = await read_task_capabilities(session, private_shared, other)
    assert non_author.can_run is True
    assert non_author.can_run_gate is False
    for principal, task, expected in (
        (author, private_shared, True),
        (admin, private_shared, True),
        (other, imported_ref, True),
    ):
        capabilities = await read_task_capabilities(session, task, principal)
        assert capabilities.can_run is True
        assert capabilities.can_run_gate is expected


def _assert_contributor_common_branches(branches: list[str], scoped: str) -> None:
    """Assert branches shared by contributor read and execute access."""
    assert "true" not in branches
    assert "tasks.contributor_id = 'contrib-1'" in branches
    assert "tasks.visibility = 'benchmark'" in branches
    assert "tasks.visibility = 'listed' AND tasks.state = 'accepted'" in branches
    assert any(
        f"tasks.visibility IN ({scoped}) AND (EXISTS (" in branch
        and "task_shares.user_id = 'contrib-1'" in branch
        for branch in branches
    )
    assert any(
        branch.startswith("tasks.task_id IN (SELECT custom_benchmark_tasks.task_id ")
        and "custom_benchmarks.visibility = 'public'" in branch
        for branch in branches
    )


def test_visible_to_anonymous_audience_and_benchmark_scope() -> None:
    """Anonymous reads cover curated tasks or scoped benchmark members safely."""
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    bench_id = uuid4()

    with pytest.raises(ValueError, match="identity-free audience"):
        visible_to(contrib, benchmark_id=bench_id)

    assert _compile(visible_to(None)) == "tasks.visibility = 'benchmark'"

    anon_bench_clause = visible_to(None, benchmark_id=bench_id)
    assert isinstance(anon_bench_clause, BooleanClauseList)
    assert anon_bench_clause.operator is operators.or_
    anon_branches = [_compile(part) for part in anon_bench_clause.clauses]
    assert len(anon_branches) == 5
    assert "true" not in anon_branches
    assert "tasks.visibility = 'benchmark'" in anon_branches
    assert "tasks.visibility = 'listed' AND tasks.state = 'accepted'" in anon_branches
    assert any(
        "task_run_returns.fork_task_id = tasks.task_id" in branch
        for branch in anon_branches
    )
    scoped_branch = next(branch for branch in anon_branches if str(bench_id) in branch)
    assert "custom_benchmark_tasks.task_id = tasks.task_id" in scoped_branch
    assert (
        "custom_benchmarks.benchmark_id = custom_benchmark_tasks.benchmark_id"
        in scoped_branch
    )
    assert f"custom_benchmarks.benchmark_id = '{bench_id}'" in scoped_branch
    assert (
        "NOT (custom_benchmarks.visibility = 'public' "
        "AND custom_benchmarks.archived_at IS NULL "
        "AND custom_benchmarks.deletion_started_at IS NULL)"
    ) in scoped_branch
    assert (
        "AND NOT (EXISTS (SELECT 1 FROM tasks AS tasks_1 "
        "WHERE tasks_1.task_id = custom_benchmark_tasks.task_id "
        "AND tasks_1.generated_origin = 'unapproved'))"
    ) in scoped_branch


def test_visible_to_grants_admin_unconditional_access() -> None:
    """Admin visibility compiles directly to literal true."""
    assert _compile(visible_to(Principal(user_id="op", role=Role.ADMIN))) == "true"


def test_visible_to_and_runnable_to_distinguish_read_and_edit_grants() -> None:
    """Contributor reads include view grants and forks; runs require edit grants."""
    contrib = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)
    read_clause = visible_to(contrib)
    run_clause = runnable_to(contrib)
    assert isinstance(read_clause, BooleanClauseList)
    assert read_clause.operator is operators.or_
    assert isinstance(run_clause, BooleanClauseList)
    assert run_clause.operator is operators.or_

    read_branches = [_compile(part) for part in read_clause.clauses]
    run_branches = [_compile(part) for part in run_clause.clauses]
    assert "tasks.visibility = 'public_fork'" in read_branches
    assert len(read_branches) == 9
    assert "public_fork" not in _compile(run_clause)
    assert "public_fork" not in _compile(visible_to(None))
    assert "public_fork" not in _compile(visible_to(None, benchmark_id=uuid4()))
    assert len(run_branches) == 7
    scoped = ", ".join(f"'{value}'" for value in sorted(SHARE_SCOPED))
    _assert_contributor_common_branches(read_branches, scoped)
    _assert_contributor_common_branches(run_branches, scoped)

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


def test_public_fork_of_a_reference_does_not_grant_gate_spend() -> None:
    """Forks inherit reference provenance, but publication grants read access only."""
    task = Task(
        contributor_id="owner",
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        forked_from_digest="sha256:" + "a" * 64,
        visibility=TaskVisibility.PUBLIC_FORK,
    )
    assert not may_run_task(Principal(user_id="viewer", role=Role.CONTRIBUTOR), task)
    assert may_run_task(Principal(user_id="owner", role=Role.CONTRIBUTOR), task)
