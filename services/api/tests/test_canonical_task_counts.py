"""Stored-count reconciliation, migration SQL, and visibility unit tests."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from score_drain_support import SyncSession

from ge_api.db.tables import (
    CanonicalDatasetTaskMember,
    CanonicalTaskViewerCount,
    JobSubmission,
)
from ge_api.services import canonical_task_counts, task_runtime_backfill
from ge_core.ports.identity import Principal, Role

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT
    / "services"
    / "api"
    / "migrations"
    / "versions"
    / "20261203_canonical_task_counts.py"
)


def _load_migration():
    """Load the STA-307 Alembic migration module directly."""
    spec = importlib.util.spec_from_file_location(
        "canonical_task_counts_migration", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scalars_result(items: list[object]) -> MagicMock:
    """Return a mock Result whose .all()/.scalars() yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.scalars.return_value = items
    return result


def test_graded_counts_with_shared_jobs_gates_evidence_and_joins_once() -> None:
    """The shared CTE is joined for both job branches, with the evidence gates."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services import run_visibility
    from ge_api.services.benchmark_access import _shared_job_ids

    shared = _shared_job_ids(None, benchmark_id=sa.null(), families=[("o", "t")]).cte(
        "shared_job_ids"
    )
    statement = run_visibility._graded_counts_select(
        [("o", "t")],
        run_visibility._public_task_runs(),
        run_visibility.public_task_trial_clause(),
        shared_jobs=shared,
    )
    sql = str(statement.compile(dialect=postgresql.dialect()))

    assert sql.count("LEFT OUTER JOIN shared_job_ids") == 2
    assert "owner_only" in sql
    assert "task_run_returns" in sql


def test_candidate_job_ids_constrain_the_lineage_anchor() -> None:
    """A keyed shared-job read walks from its candidate instead of every lineage row."""
    from uuid import uuid4

    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import JobSubmission
    from ge_api.services.benchmark_access import shared_job

    job_id = uuid4()
    statement = shared_job(
        None, JobSubmission.job_id, candidate_job_ids=(job_id,)
    ).compile(dialect=postgresql.dialect())

    assert [job_id] in statement.params.values()


def test_two_family_shared_job_predicates_compile() -> None:
    """Two family filters in one statement get distinct anonymous CTEs."""
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import JobSubmission
    from ge_api.services.benchmark_access import shared_job

    first = shared_job(None, JobSubmission.job_id, families=[("o", "t")])
    second = shared_job(None, JobSubmission.job_id, families=[("p", "u")])
    sql = str(
        sa.select(JobSubmission.job_id)
        .where(first)
        .where(second)
        .compile(dialect=postgresql.dialect())
    )

    assert sql.count("task_run_returns") >= 2


def test_shared_job_is_a_set_based_job_id_clause() -> None:
    """The sharing rule is one uncorrelated job-id clause, not a per-row walk."""
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import JobSubmission
    from ge_api.services.benchmark_access import shared_job

    clause = shared_job(None, JobSubmission.job_id, benchmark_id=sa.null())
    family_clause = shared_job(
        None, JobSubmission.job_id, benchmark_id=sa.null(), families=[("o", "t")]
    )
    assert " IN (SELECT " in str(
        sa.select(family_clause).compile(dialect=postgresql.dialect())
    )

    assert isinstance(clause, sa.sql.elements.BinaryExpression)
    assert clause.operator is sa.sql.operators.in_op
    sql = str(sa.select(clause).compile(dialect=postgresql.dialect()))
    assert " IN (SELECT " in sql


@pytest.mark.parametrize("families", [None, [("o", "t")]])
def test_the_lineage_arm_reads_its_jobs_through_job_submissions(
    families: list[tuple[str, str]] | None,
) -> None:
    """The walk's jobs come back through `job_submissions`, whose statistics size the
    set, so Postgres hashes it instead of rescanning it per row (STA-946)."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services.benchmark_access import _shared_job_ids

    viewer = Principal(user_id="viewer", role=Role.CONTRIBUTOR)
    ids = _shared_job_ids(viewer, families=families)

    _, lineage = ids.selects
    assert lineage.get_final_froms() == [JobSubmission.__table__]
    assert [c.name for c in lineage.selected_columns] == ["job_id"]
    # Only the walk's origins that reach a shared run, never every job.
    kept = lineage.whereclause
    assert kept.operator is sa.sql.operators.in_op
    assert kept.left.compare(JobSubmission.__table__.c.job_id)
    (origin,) = kept.right.element.selected_columns
    assert (origin.name, origin.table.recursive) == ("origin_job_id", True)
    reaches = kept.right.element.whereclause
    assert reaches.operator is sa.sql.operators.in_op
    assert reaches.left.compare(origin.table.c.job_id)


def test_shared_job_family_filter_includes_returned_forks() -> None:
    """The family shortcut includes a fork by its parent's family."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services.benchmark_access import _shared_job_ids

    ids = _shared_job_ids(None, benchmark_id=sa.null(), families=[("o", "t")])
    sql = str(sa.select(ids.subquery()).compile(dialect=postgresql.dialect()))

    assert "task_run_returns" in sql
    assert "parent_org" in sql
    assert "task_run_returns" in sql


def test_migration_adds_count_columns_viewer_table_and_backfill() -> None:
    """Upgrade adds the member columns/checks, viewer override table, and backfill."""
    module = _load_migration()
    op = MagicMock()
    op.f = lambda name: name
    with patch.object(module, "op", op):
        module.upgrade()

    added_cols = {call.args[1].name for call in op.add_column.call_args_list}
    assert added_cols == {
        "signed_in_run_count",
        "signed_in_graded_trial_count",
        "public_run_count",
        "public_graded_trial_count",
        "run_readiness",
    }
    assert any(
        call.args[0] == "canonical_task_viewer_counts"
        for call in op.create_table.call_args_list
    )
    executed = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert "UPDATE canonical_dataset_task_members m" in executed
    assert "INSERT INTO canonical_task_viewer_counts" in executed
    # Backfill excludes additional-grade jobs and aligns run_admission branches.
    assert "authoritative_counted_trials" in executed
    assert "complete_grade_trials" in executed
    assert "visitor_trial" in executed
    assert "js.grading_purpose IS DISTINCT FROM 'additional'" in executed
    assert (
        "WHEN t.visibility IN ('private', 'shared', 'collaborative') THEN "
        "jsonb_build_object(\n                'runnable', false,\n"
        "                'admission', 'needs_trust'"
    ) in executed
    assert "WHEN t.generated_origin IS NOT NULL THEN" in executed
    assert "validity_gate_results vgr" in executed
    assert "bt.generated_origin IS DISTINCT FROM 'unapproved'" in executed


@pytest.mark.asyncio
async def test_refresh_canonical_task_counts_stores_shared_and_sparse_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared counts go on member rows; viewer table stores ONLY diffs from baseline."""
    did = uuid4()
    tid = uuid4()
    member = CanonicalDatasetTaskMember(
        dataset_id=did,
        ordinal=0,
        task_id=tid,
        task_digest="sha256:" + "0" * 64,
        org="o",
        name="t",
        title="Task",
        tags=[],
        app_slugs=[],
        visibility="benchmark",
        provenance="benchmark_reference",
        state="accepted",
        version=1,
        digest="sha256:" + "0" * 64,
        created_at=SimpleNamespace(),  # type: ignore[arg-type]
        search_text="t task",
        signed_in_run_count=0,
        signed_in_graded_trial_count=0,
        public_run_count=0,
        public_graded_trial_count=0,
        run_readiness=None,
    )
    stale_a = CanonicalTaskViewerCount(
        key="user:stale_a",
        task_org="o",
        task_name="t",
        run_count=1,
        graded_trial_count=1,
    )
    stale_b = CanonicalTaskViewerCount(
        key="user:stale_b",
        task_org="o",
        task_name="t",
        run_count=1,
        graded_trial_count=1,
    )
    session = AsyncMock()
    session.sync_session = SyncSession()
    session.info = session.sync_session.info
    session.scalars.side_effect = [
        _scalars_result([member]),
        _scalars_result([]),  # custom member rows
        _scalars_result([SimpleNamespace(task_id=tid)]),
        _scalars_result([stale_a, stale_b]),
    ]
    session.execute.side_effect = [
        _scalars_result([]),  # custom members' operator key rows, locked first
        _scalars_result([("alice", Role.CONTRIBUTOR), ("bob", Role.CONTRIBUTOR)]),
        SimpleNamespace(rowcount=2),  # single set-based delete for both stale rows
        SimpleNamespace(rowcount=2),  # upsert audience:evidence + user:alice
    ]
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "t")]),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "all_audience_graded_counts",
        AsyncMock(
            return_value=(
                {("o", "t"): (1, 1)},  # public
                {("o", "t"): (1, 1)},  # signed_in
                {("o", "t"): (2, 2)},  # evidence
                {("o", "t"): [uuid4()]},  # candidate_jobs
            )
        ),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "run_readiness",
        AsyncMock(
            return_value={
                tid: SimpleNamespace(runnable=True, admission="accepted", reason=None)
            }
        ),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "_candidate_user_ids",
        AsyncMock(return_value={"alice", "bob"}),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "_viewer_access_signatures",
        AsyncMock(
            return_value={
                "alice": (False, "alice", (), (), ()),
                "bob": (False, "", (), (), ()),
            }
        ),
    )
    # Alice sees 3 (owner_only + private); Bob matches baseline 1 (not written!).
    monkeypatch.setattr(
        canonical_task_counts,
        "batch_task_graded_counts",
        AsyncMock(
            return_value={
                "alice": {("o", "t"): (3, 3)},
                "bob": {("o", "t"): (1, 1)},
            }
        ),
    )

    changed = await canonical_task_counts.refresh_canonical_task_counts(
        session, families=[("o", "t")]
    )

    assert changed > 0
    assert (member.signed_in_run_count, member.signed_in_graded_trial_count) == (1, 1)
    assert (member.public_run_count, member.public_graded_trial_count) == (1, 1)
    assert member.run_readiness == {
        "runnable": True,
        "admission": "accepted",
        "reason": None,
    }
    # Verify the pg_insert upsert wrote ONLY audience:evidence and user:alice,
    # NOT user:bob.
    upsert_stmt = session.execute.await_args_list[-1].args[0]
    compiled = upsert_stmt.compile()
    params_text = repr(compiled.params)
    assert "audience:evidence" in params_text
    assert "user:alice" in params_text
    assert "user:bob" not in params_text
    delete_sql = str(session.execute.await_args_list[2].args[0])
    assert "DELETE FROM canonical_task_viewer_counts" in delete_sql
    assert "unnest" in delete_sql.lower()


@pytest.mark.asyncio
async def test_backfill_task_runtime_refreshes_canonical_member_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime backfill refreshes stored readiness for updated canonical tasks."""
    tid = uuid4()
    task = SimpleNamespace(
        task_id=tid,
        qualified_name="o/t",
        archive_digest="sha256:" + "a" * 64,
        runtime_verifier_environment_mode=None,
        runtime_has_explicit_steps=None,
        runtime_image_references=None,
        runtime_image_policy=None,
        runtime_index_revision=None,
        case_key=None,
    )
    session = AsyncMock()
    session.scalars.return_value = [task]
    runtime = SimpleNamespace(
        verifier_environment_mode="isolated",
        has_explicit_steps=False,
        has_team=False,
        image_references=["python:3.12"],
        image_policy="prebuilt",
        declared_limits=SimpleNamespace(retain=Mock()),
    )
    monkeypatch.setattr(
        task_runtime_backfill,
        "facts_from_storage",
        AsyncMock(return_value=(runtime, None)),
    )
    readiness = AsyncMock(return_value=1)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", readiness
    )

    report = await task_runtime_backfill.backfill_task_runtime(session, storage=Mock())
    assert report.updated == 1
    readiness.assert_awaited_once_with(session, [tid])


@pytest.mark.asyncio
async def test_candidate_user_ids_avoids_triple_outer_join() -> None:
    """Benchmark candidate lookup unions disjoint tables instead of triple outerjoin."""
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    await canonical_task_counts._candidate_user_ids(session, [("o", "t")])
    arms = [str(arm) for arm in session.scalars.await_args.args[0].selects]
    # All but a teammate's run, which opens by whether an archive has closed its task.
    stmt_sql = " ".join(arm for arm in arms if _TEAMMATES not in " ".join(arm.split()))
    assert "LEFT OUTER JOIN run_group_tasks" not in stmt_sql
    assert "LEFT OUTER JOIN run_group_jobs" not in stmt_sql
    assert "LEFT OUTER JOIN run_group_attempt_executions" not in stmt_sql
    assert "tasks.contributor_id" in stmt_sql
    assert "custom_benchmark_tasks" in stmt_sql
    assert "archived_at" not in stmt_sql
    assert "deletion_started_at" not in stmt_sql


#: The join from an organization's members to its tasks.
_MEMBERS = (
    "FROM organization_members JOIN tasks ON tasks.organization_id ="
    " organization_members.organization_id"
)
#: The join from an organization's members to the runs it opens to them.
_TEAMMATES = (
    "AS opened ON opened.organization_id = organization_members.organization_id"
)


@pytest.mark.asyncio
async def test_a_member_is_not_counted_with_a_look_alike_outside() -> None:
    """Two accounts with the same shares count apart when one is in an organization."""

    async def execute(statement):
        """Both accounts' shares, and the membership when the statement asks for it."""
        sql = str(statement)
        rows = [("bm_share", user, "bench") for user in ("inside", "outside")]
        if "organizations.kind" in sql and "organization_members.user_id" in sql:
            rows.append(("member", "inside", "organization"))
        return SimpleNamespace(all=lambda: rows)

    signatures = await canonical_task_counts._viewer_access_signatures(
        SimpleNamespace(execute=execute),  # type: ignore[arg-type]
        [(user, Role.CONTRIBUTOR) for user in ("inside", "outside")],
    )
    assert signatures["inside"] != signatures["outside"]


@pytest.mark.asyncio
async def test_members_count_a_run_that_moved_to_their_version() -> None:
    """Counting a task's runs, or one account's, includes the members of the shared
    organization whose version a retry or regrade moved a run onto."""
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    session.execute.return_value = SimpleNamespace(all=list)
    await canonical_task_counts._candidate_user_ids(session, [("o", "t")])
    await canonical_task_counts.refresh_user_canonical_task_counts(session, "u")
    for call in (session.scalars, session.execute):
        sql = " ".join(str(call.await_args.args[0]).split())
        assert _MEMBERS in sql
        _, _, members = sql.partition(_MEMBERS)
        assert "organizations.kind" in members
        assert "retry_of_trial_id" in members
        assert "IS DISTINCT FROM" in members or "IS NOT DISTINCT FROM" in members


@pytest.mark.asyncio
async def test_members_count_the_runs_their_organization_opens() -> None:
    """Counting a task's runs reads its own runs for teammates, and counting one
    account's reads every run its memberships open."""
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    session.execute.return_value = SimpleNamespace(all=list)
    await canonical_task_counts._candidate_user_ids(session, [("o", "t")])
    await canonical_task_counts.refresh_user_canonical_task_counts(session, "u")
    family, account = (
        [
            sql
            for arm in call.await_args.args[0].selects
            if _TEAMMATES in (sql := " ".join(str(arm).split()))
        ]
        for call in (session.scalars, session.execute)
    )
    ((family_sql,), (account_sql,)) = family, account
    in_family = "WHERE job_submissions.task_id IN (SELECT family_task_ids.task_id"
    # Each way a run is the organization's: in a group, regrading one's run, or alone.
    grouped, alone = family_sql.split("AS group_runs", 1)
    for runs in (*grouped.split(" UNION ALL "), alone):
        assert in_family in runs
    assert in_family not in account_sql
    assert "organization_members.user_id = :user_id_1" in account_sql


@pytest.mark.asyncio
async def test_startup_reconcile_only_reads_pending_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup runs only the two partial-index pending-readiness passes."""
    passes = AsyncMock(return_value=0)
    monkeypatch.setattr(canonical_task_counts, "run_startup_reconcile_pass", passes)
    executed: list[str] = []

    class _Session:
        """Minimal async session context stub for startup SQL assertions."""

        async def __aenter__(self):
            """Enter the stub async context."""
            return self

        async def __aexit__(self, *_a):
            """Exit the stub async context."""
            return False

        async def execute(self, stmt):
            """Record *stmt* SQL and return an empty scalar result."""
            executed.append(str(stmt))
            result = MagicMock()
            result.scalars.return_value = _scalars_result([])
            return result

        async def rollback(self):
            """No-op rollback stub."""
            return None

        async def commit(self):
            """No-op commit stub."""
            return None

    await canonical_task_counts.refresh_all_canonical_task_counts(lambda: _Session())  # type: ignore[arg-type]
    assert executed == []
    assert passes.await_count == 2
    canonical_pass = passes.await_args_list[0].kwargs
    custom_pass = passes.await_args_list[1].kwargs
    assert canonical_pass["lock_name"] == "ge.canonical_task_counts.startup"
    assert custom_pass["lock_name"] == "ge.custom_member_counts.startup"
    canonical_sql = str(canonical_pass["drift_stmt"])
    custom_sql = str(custom_pass["drift_stmt"])
    assert "canonical_dataset_task_members.run_readiness IS NULL" in canonical_sql
    assert "custom_benchmark_task_members.run_readiness IS NULL" in custom_sql
    for forbidden in (
        "job_submissions",
        "trials",
        "task_shares",
        "custom_benchmarks",
        "task_run_returns",
        "canonical_task_viewer_counts",
    ):
        assert forbidden not in canonical_sql
        assert forbidden not in custom_sql


def test_member_tables_declare_pending_readiness_partial_indexes() -> None:
    """Both member models declare the partial index serving startup recovery."""
    from ge_api.db.tables import (
        CanonicalDatasetTaskMember,
        CustomBenchmarkTaskMember,
    )

    canonical_idx = {
        idx.name: idx for idx in CanonicalDatasetTaskMember.__table__.indexes
    }
    pending_canonical = canonical_idx["ix_canonical_task_members_pending_readiness"]
    assert [c.name for c in pending_canonical.columns] == ["dataset_id"]
    assert (
        str(pending_canonical.dialect_options["postgresql"]["where"])
        == "run_readiness IS NULL"
    )

    custom_idx = {idx.name: idx for idx in CustomBenchmarkTaskMember.__table__.indexes}
    pending_custom = custom_idx["ix_custom_benchmark_task_members_pending_readiness"]
    assert [c.name for c in pending_custom.columns] == ["org", "name"]
    assert (
        str(pending_custom.dialect_options["postgresql"]["where"])
        == "run_readiness IS NULL"
    )


def test_pending_readiness_migration_uses_concurrent_indexes_without_dml() -> None:
    """The STA-441 PR 1 migration creates partial indexes concurrently with no DML."""
    from contextlib import contextmanager
    from pathlib import Path
    from runpy import run_path

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "20261205_pending_readiness_partial_indexes.py"
    )
    source = migration_path.read_text()
    for forbidden in ("INSERT ", "UPDATE ", "DELETE "):
        assert forbidden not in source.upper()

    mod = run_path(str(migration_path))
    events: list[tuple[str, object]] = []
    in_autocommit = False

    @contextmanager
    def autocommit_block():
        """Track autocommit block boundaries for concurrent DDL checks."""
        nonlocal in_autocommit
        in_autocommit = True
        events.append(("autocommit_enter", None))
        try:
            yield
        finally:
            in_autocommit = False
            events.append(("autocommit_exit", None))

    fake_ctx = SimpleNamespace(as_sql=False, autocommit_block=autocommit_block)

    def execute_validity(stmt, params):
        """Return False for the first index to exercise INVALID index recovery."""
        assert in_autocommit
        assert "pg_index" in str(stmt)
        canonical_idx_name = "ix_canonical_task_members_pending_readiness"
        val = False if params["name"] == canonical_idx_name else None
        return SimpleNamespace(scalar=lambda: val)

    fake_bind = SimpleNamespace(execute=execute_validity)

    def fake_drop_index(name, **kwargs):
        """Record a DROP INDEX; concurrent drops must run in autocommit."""
        if kwargs.get("postgresql_concurrently"):
            assert in_autocommit
        events.append(("drop", (name, kwargs)))

    def fake_create_index(name, table, columns, **kwargs):
        """Record a concurrent partial CREATE INDEX inside the autocommit block."""
        assert in_autocommit
        assert kwargs["postgresql_concurrently"] is True
        assert kwargs["if_not_exists"] is True
        assert str(kwargs["postgresql_where"]) == "run_readiness IS NULL"
        events.append(("create", (name, table, list(columns))))

    fake_op = SimpleNamespace(
        get_context=lambda: fake_ctx,
        get_bind=lambda: fake_bind,
        drop_index=fake_drop_index,
        create_index=fake_create_index,
    )
    mod["upgrade"].__globals__["op"] = fake_op
    mod["downgrade"].__globals__["op"] = fake_op

    mod["upgrade"]()
    assert [e[0] for e in events] == [
        "autocommit_enter",
        "drop",
        "create",
        "create",
        "autocommit_exit",
    ]
    assert events[2][1] == (
        "ix_canonical_task_members_pending_readiness",
        "canonical_dataset_task_members",
        ["dataset_id"],
    )
    assert events[3][1] == (
        "ix_custom_benchmark_task_members_pending_readiness",
        "custom_benchmark_task_members",
        ["org", "name"],
    )

    events.clear()
    mod["downgrade"]()
    assert [e[0] for e in events] == ["drop", "drop"]
    assert events[0][1][0] == "ix_custom_benchmark_task_members_pending_readiness"
    assert events[1][1][0] == "ix_canonical_task_members_pending_readiness"


def _assert_orphan_anti_joins(stmt: Any) -> None:
    """Assert *stmt* deletes viewer counts only when NOT EXISTS in both member tables
    correlated on `(org, name)` — semantic AST check, immune to SQL formatting."""
    from sqlalchemy.sql import operators
    from sqlalchemy.sql.elements import BinaryExpression, Grouping, UnaryExpression
    from sqlalchemy.sql.selectable import Exists

    clauses = getattr(stmt.whereclause, "clauses", (stmt.whereclause,))
    anti_joins: dict[str, set[tuple[str, str]]] = {}
    for clause in clauses:
        if not (
            isinstance(clause, UnaryExpression) and clause.operator is operators.inv
        ):
            continue
        inner = clause.element
        if isinstance(inner, Grouping):
            inner = inner.element
        if not isinstance(inner, Exists):
            continue
        sub = inner.element
        tables = {t.name for t in sub.get_final_froms()} - {
            "canonical_task_viewer_counts"
        }
        assert len(tables) == 1
        table_name = next(iter(tables))
        sub_clauses = getattr(sub.whereclause, "clauses", (sub.whereclause,))
        eq_pairs: set[tuple[str, str]] = set()
        for pred in sub_clauses:
            if isinstance(pred, BinaryExpression) and pred.operator is operators.eq:
                left = f"{pred.left.table.name}.{pred.left.name}"
                right = f"{pred.right.table.name}.{pred.right.name}"
                eq_pairs.add((left, right))
        anti_joins[table_name] = eq_pairs

    for member_table in (
        "canonical_dataset_task_members",
        "custom_benchmark_task_members",
    ):
        assert member_table in anti_joins, (
            f"Missing negated NOT EXISTS anti-join against {member_table}"
        )
        assert anti_joins[member_table] == {
            (f"{member_table}.org", "canonical_task_viewer_counts.task_org"),
            (f"{member_table}.name", "canonical_task_viewer_counts.task_name"),
        }


@pytest.mark.asyncio
async def test_refresh_canonical_task_counts_deletes_orphans_in_mixed_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requested families filtered out by `_resolve_target_families` (no remaining
    members) delete viewer counts with a NOT EXISTS guard, both alone and mixed."""
    sync = SimpleNamespace(
        get_nested_transaction=lambda: None,
        get_transaction=lambda: None,
        info={},
    )
    session = AsyncMock()
    session.sync_session = sync
    session.info = sync.info
    session.execute.return_value = SimpleNamespace(rowcount=2)
    member = SimpleNamespace(org="org-keep", name="task-keep", task_id=uuid4())
    # `_resolve_target_families` returns only families that still hold member rows.
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("org-keep", "task-keep")]),
    )
    monkeypatch.setattr(
        canonical_task_counts, "_lock_member_rows", AsyncMock(return_value=[member])
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "all_audience_graded_counts",
        AsyncMock(return_value=({}, {}, {}, {})),
    )
    monkeypatch.setattr(
        canonical_task_counts, "_update_member_rows", AsyncMock(return_value=0)
    )
    reconcile = AsyncMock(return_value=0)
    monkeypatch.setattr(canonical_task_counts, "_reconcile_viewer_overrides", reconcile)
    deleted = await canonical_task_counts.refresh_canonical_task_counts(
        session,
        families=[("org-gone", "task-gone"), ("org-keep", "task-keep")],
        include_readiness=False,
    )
    assert deleted == 2
    stmt = session.execute.await_args.args[0]
    assert "DELETE FROM canonical_task_viewer_counts" in str(stmt)
    _assert_orphan_anti_joins(stmt)
    assert reconcile.await_args.args[1] == [("org-keep", "task-keep")]

    # All-orphan batch: resolver returns [] and refresh still deletes orphan counts.
    session.execute.reset_mock()
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[]),
    )
    deleted_only = await canonical_task_counts.refresh_canonical_task_counts(
        session, families=[("org-gone", "task-gone")]
    )
    assert deleted_only == 2
    stmt_only = session.execute.await_args.args[0]
    assert "DELETE FROM canonical_task_viewer_counts" in str(stmt_only)
    _assert_orphan_anti_joins(stmt_only)


@pytest.mark.asyncio
async def test_queue_benchmark_families_coalesces_same_xact_and_sets_drain_only() -> (
    None
):
    """queue_benchmark_families inserts drain_only=True once per tx per family."""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=2)
    bid = uuid4()
    count = await canonical_task_counts.queue_benchmark_families(session, bid)
    assert count == 2
    stmt_sql = str(session.execute.await_args.args[0])
    assert (
        "INSERT INTO score_refresh_queue "
        "(task_org, task_name, queued_by_insert, drain_only)" in stmt_sql
    )
    assert "txid_current()" in stmt_sql


@pytest.mark.asyncio
async def test_lock_canonical_members_enforces_rows_before_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acquiring member rows after `families` stage raises LockOrderError."""
    from ge_api.services import lock_order

    tx = SimpleNamespace(parent=None)

    class _FakeSyncSession:
        """Minimal sync session stub exposing transaction nesting checks."""

        def get_nested_transaction(self):
            """Return no savepoint transaction."""
            return None

        def get_transaction(self):
            """Return the active root transaction token."""
            return tx

    session = SimpleNamespace(
        info={},
        sync_session=_FakeSyncSession(),
        execute=AsyncMock(return_value=MagicMock(**{"all.return_value": []})),
    )
    lock_order.reach(session, "families", "score:o/t")  # type: ignore[arg-type]
    monkeypatch.setattr(
        canonical_task_counts, "_expand_families", AsyncMock(return_value={("o", "t")})
    )
    with pytest.raises(lock_order.LockOrderError):
        await canonical_task_counts.lock_canonical_members(
            session,
            families=[("o", "t")],  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_reconcile_viewer_overrides_coalesces_benchmark_share_recipients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recipients with identical share signatures share one batched lookup."""
    batch = AsyncMock(return_value={"u1": {("o", "t"): (2, 2)}})
    monkeypatch.setattr(canonical_task_counts, "batch_task_graded_counts", batch)
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    session.execute.side_effect = [
        _scalars_result([("u1", Role.CONTRIBUTOR), ("u2", Role.CONTRIBUTOR)]),
        _scalars_result(
            [
                ("bm_share", "u1", "bm-1"),
                ("bm_share", "u2", "bm-1"),
            ]
        ),
        SimpleNamespace(rowcount=2),
    ]
    changed = await canonical_task_counts._reconcile_viewer_overrides(
        session,
        [("o", "t")],
        {("o", "t"): (1, 1)},
        {("o", "t"): (2, 2)},
        user_ids=["u1", "u2"],
    )
    assert changed == 2
    assert len(batch.await_args.args[1]) == 1
    upsert_stmt = session.execute.await_args_list[-1].args[0]
    params_text = repr(upsert_stmt.compile().params)
    assert "user:u1" in params_text and "user:u2" in params_text


@pytest.mark.asyncio
async def test_batch_task_graded_counts_executes_single_union_query() -> None:
    """Multiple distinct principals are evaluated in one UNION ALL SQL query."""
    from ge_api.services.run_visibility import batch_task_graded_counts

    session = AsyncMock()
    session.execute.return_value = _scalars_result(
        [("u1", "o", "t", 2, 1), ("u2", "o", "t", 3, 2)]
    )
    out = await batch_task_graded_counts(
        session,
        [
            Principal(user_id="u1", role=Role.CONTRIBUTOR),
            Principal(user_id="u2", role=Role.CONTRIBUTOR),
        ],
        [SimpleNamespace(org="o", name="t")],
    )
    select_sqls = [
        str(c.args[0])
        for c in session.execute.await_args_list
        if "UNION ALL" in str(c.args[0])
    ]
    assert len(select_sqls) == 1
    assert len(session.execute.await_args_list) == 3  # plan_as enter + query + exit
    assert "unnest" in select_sqls[0].lower()
    assert out["u1"][("o", "t")] == (2, 1)
    assert out["u2"][("o", "t")] == (3, 2)


@pytest.mark.asyncio
async def test_reconcile_viewer_overrides_separates_task_authors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task authors keep distinct access signatures and never share counts."""
    batch = AsyncMock(
        return_value={"author1": {("o", "t"): (3, 3)}, "u2": {("o", "t"): (2, 2)}}
    )
    monkeypatch.setattr(canonical_task_counts, "batch_task_graded_counts", batch)
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    session.execute.side_effect = [
        _scalars_result([("author1", Role.CONTRIBUTOR), ("u2", Role.CONTRIBUTOR)]),
        _scalars_result(
            [
                ("own", "author1", ""),
                ("bm_share", "author1", "bm-1"),
                ("bm_share", "u2", "bm-1"),
            ]
        ),
        SimpleNamespace(rowcount=2),
    ]
    changed = await canonical_task_counts._reconcile_viewer_overrides(
        session,
        [("o", "t")],
        {("o", "t"): (1, 1)},
        {("o", "t"): (3, 3)},
        user_ids=["author1", "u2"],
    )
    assert changed == 2
    assert len(batch.await_args.args[1]) == 2
    assert "tasks.contributor_id" in str(session.execute.await_args_list[1].args[0])


@pytest.mark.asyncio
async def test_batch_task_graded_counts_binds_arrays_not_per_family_tuples() -> None:
    """Bind parameter count is constant in family count, well below 32k limit."""
    from ge_api.services.run_visibility import batch_task_graded_counts

    async def _param_count(num_families: int) -> int:
        """Execute `batch_task_graded_counts` and return bound SQL param count."""
        session = AsyncMock()
        session.execute.return_value = _scalars_result([])
        families = [
            SimpleNamespace(org="o", name=f"t-{i}") for i in range(num_families)
        ]
        await batch_task_graded_counts(
            session,
            [
                Principal(user_id="u1", role=Role.CONTRIBUTOR),
                Principal(user_id="u2", role=Role.CONTRIBUTOR),
                Principal(user_id="u3", role=Role.CONTRIBUTOR),
            ],
            families,
        )
        return len(session.execute.await_args_list[1].args[0].compile().params)

    assert await _param_count(600) == await _param_count(10) < 500


@pytest.mark.asyncio
async def test_resolve_target_families_expands_run_job_ids() -> None:
    """run_job_ids expands to all task families executing in those runs."""
    jid = uuid4()
    session = AsyncMock()
    session.execute.side_effect = [
        _scalars_result([("o", "ended")]),
        _scalars_result([]),
        _scalars_result([]),
        _scalars_result([("o", "ended")]),
    ]
    resolved = await canonical_task_counts._resolve_target_families(
        session, run_job_ids=[jid]
    )
    assert resolved == [("o", "ended")]
    assert "run_group_attempt_executions" in str(
        session.execute.await_args_list[0].args[0]
    )


@pytest.mark.asyncio
async def test_audience_signed_in_builds_one_family_scoped_shared_job_cte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """signed_in passes its families once to the shared-job set, not to a predicate."""
    from ge_api.services import run_visibility

    called: list[dict[str, object]] = []

    def fake_ids(_principal, **kwargs):
        """Record the arguments and return a selectable job-id set."""
        called.append(kwargs)
        return sa.select(JobSubmission.job_id).where(sa.false())

    monkeypatch.setattr(run_visibility, "_shared_job_ids", fake_ids)
    monkeypatch.setattr(
        run_visibility,
        "_graded_counts_for_clauses",
        AsyncMock(return_value={("o", "t"): (1, 1)}),
    )
    assert await run_visibility.audience_graded_counts(
        AsyncMock(), "signed_in", [("o", "t")]
    ) == {("o", "t"): (1, 1)}
    assert called == [{"benchmark_id": sa.null(), "families": [("o", "t")]}]


@pytest.mark.asyncio
async def test_batch_task_graded_counts_single_principal_accepts_generator() -> None:
    """One-shot iterables still return counts when principals has a single item."""
    from ge_api.services.run_visibility import batch_task_graded_counts

    session = AsyncMock()
    session.execute.return_value = _scalars_result([("o", "t", 4, 3)])
    gen = (SimpleNamespace(org="o", name="t") for _ in range(1))
    out = await batch_task_graded_counts(
        session, [Principal(user_id="u1", role=Role.CONTRIBUTOR)], gen
    )
    assert out == {"u1": {("o", "t"): (4, 3)}}


@pytest.mark.asyncio
async def test_audience_graded_counts_compiles_distinct_audience_predicates() -> None:
    """Public, signed_in, and evidence predicates compile with distinct filters."""
    from ge_api.services import run_visibility

    sql_by_audience: dict[str, str] = {}
    for audience in ("public", "signed_in", "evidence"):
        session = AsyncMock()
        session.execute.return_value = _scalars_result([("o", "t", 1, 1)])
        out = await run_visibility.audience_graded_counts(
            session,
            audience,
            [("o", "t")],
        )
        assert out == {("o", "t"): (1, 1)}
        sql_by_audience[audience] = str(session.execute.await_args_list[1].args[0])

    assert sql_by_audience["public"] != sql_by_audience["signed_in"]
    assert sql_by_audience["signed_in"] != sql_by_audience["evidence"]
    assert "custom_benchmark_tasks" in sql_by_audience["signed_in"]
    assert "owner_only" in sql_by_audience["evidence"]


@pytest.mark.asyncio
async def test_invalidate_viewer_overrides_targets_benchmark_and_family_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """invalidate_viewer_overrides locks canonical members before deleting rows."""
    events: list[str] = []

    async def fake_lock(_session, *, families=()):
        """Record canonical-member lock stage before override deletion."""
        events.append("lock_members")
        return list(families)

    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", fake_lock)

    async def record_execute(stmt):
        """Record SQL statements and return stub query/delete results."""
        sql = str(stmt)
        events.append("delete" if "DELETE" in sql else "select_fams")
        res = MagicMock()
        res.all.return_value = [("o", "t")]
        res.rowcount = 2
        return res

    session = AsyncMock()
    session.execute.side_effect = record_execute
    bid = uuid4()
    removed = await canonical_task_counts.invalidate_viewer_overrides(
        session, "guest", benchmark_id=bid
    )
    assert removed == 2
    assert events == ["select_fams", "lock_members", "delete"]
    sql_bm = str(session.execute.await_args_list[-1].args[0])
    assert "DELETE FROM canonical_task_viewer_counts" in sql_bm
    assert "unnest" in sql_bm.lower()

    events.clear()
    session.execute.reset_mock()
    removed_fam = await canonical_task_counts.invalidate_viewer_overrides(
        session, "guest", families=[("o", "t")]
    )
    assert removed_fam == 2
    assert events == ["lock_members", "delete"]
    sql_fam = str(session.execute.await_args_list[-1].args[0])
    assert "DELETE FROM canonical_task_viewer_counts" in sql_fam
    assert "unnest" in sql_fam.lower()


@pytest.mark.asyncio
async def test_reconcile_viewer_overrides_batches_upserts_under_driver_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Large override sets split into <=5,000-row batches below asyncpg's 32k limit."""
    families = [("o", f"t-{i}") for i in range(5005)]
    counts = {fam: (2, 2) for fam in families}
    monkeypatch.setattr(
        canonical_task_counts,
        "batch_task_graded_counts",
        AsyncMock(return_value={"alice": counts}),
    )
    session = AsyncMock()
    session.scalars.return_value = _scalars_result([])
    session.execute.side_effect = [
        _scalars_result([("alice", Role.CONTRIBUTOR)]),
        _scalars_result([("own", "alice", "")]),
        SimpleNamespace(rowcount=5000),
        SimpleNamespace(rowcount=5),
    ]
    changed = await canonical_task_counts._reconcile_viewer_overrides(
        session,
        families,
        {fam: (1, 1) for fam in families},
        {fam: (2, 2) for fam in families},
        user_ids=["alice"],
    )
    assert changed == 5005
    upsert_calls = session.execute.await_args_list[2:]
    assert len(upsert_calls) == 2
    assert len(upsert_calls[0].args[0].compile().params) == 25000
    assert len(upsert_calls[1].args[0].compile().params) == 25
