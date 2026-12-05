"""Custom benchmark member counts, readiness and run keys (STA-374), mocked."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import CustomBenchmarkTaskMember
from ge_api.services import canonical_task_counts, lock_order, publication_ranking
from ge_api.services.task_access import edits_through_shares
from ge_api.services.task_keys import SOURCES, task_run_key_sql
from ge_api.services.user_permissions import SOURCES as PERMISSION_SOURCES
from ge_api.services.user_permissions import permission_sql
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role

_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _result(items: list[object]) -> MagicMock:
    """A mock Result whose `.all()` and `.scalars()` yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.scalars.return_value = items
    return result


def _sql(statement: Any) -> str:
    """*statement* compiled for Postgres with its literals inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _member(task_id: Any) -> CustomBenchmarkTaskMember:
    """A pending custom member row of family `o/t`, shaped as the projection writes."""
    return CustomBenchmarkTaskMember(
        benchmark_id=uuid4(),
        ordinal=0,
        task_id=task_id,
        task_digest="sha256:" + "0" * 64,
        contributor_id="owner",
        org="o",
        name="t",
        title="Task",
        tags=[],
        app_slugs=[],
        visibility="private",
        provenance="human",
        state="draft",
        version=1,
        digest="sha256:" + "0" * 64,
        created_at=SimpleNamespace(),
        signed_in_run_count=0,
        signed_in_graded_trial_count=0,
        public_run_count=0,
        public_graded_trial_count=0,
        run_readiness=None,
    )


def _recording_session() -> tuple[SimpleNamespace, list[str]]:
    """A session that records every statement it runs, in order."""
    seen: list[str] = []

    async def run(statement: Any) -> MagicMock:
        """Record *statement* and return an empty result."""
        seen.append(_sql(statement))
        return _result([])

    tx = SimpleNamespace(parent=None)
    sync = SimpleNamespace(
        get_nested_transaction=lambda: None, get_transaction=lambda: tx
    )
    session = SimpleNamespace(info={}, sync_session=sync, execute=run, scalars=run)
    return session, seen


@pytest.mark.asyncio
async def test_resolve_keeps_a_family_only_custom_members_hold() -> None:
    """The last filter reads both member tables, so a custom-only family survives."""
    session = AsyncMock()
    session.execute.side_effect = [_result([]), _result([]), _result([("o", "t")])]
    resolved = await canonical_task_counts._resolve_target_families(
        session, families=[("o", "t")]
    )
    assert resolved == [("o", "t")]
    final = str(session.execute.await_args_list[-1].args[0])
    assert "FROM canonical_dataset_task_members" in final
    assert "FROM custom_benchmark_task_members" in final


@pytest.mark.asyncio
async def test_member_locks_take_custom_task_keys_before_custom_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Canonical rows, then each custom member's operator key row, then custom rows, in
    the projection's order; a lock alone selects only each row's key, as main did."""
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "t")]),
    )
    session, seen = _recording_session()
    await canonical_task_counts.lock_canonical_members(
        session,
        families=[("o", "t")],
    )
    assert len(seen) == 3
    canonical, keys, custom = seen
    assert canonical.startswith(
        "SELECT canonical_dataset_task_members.dataset_id, "
        "canonical_dataset_task_members.ordinal \nFROM"
    )
    assert canonical.endswith("FOR UPDATE")
    assert keys.startswith("SELECT task_keys.task_id")
    assert "task_keys.key = 'audience:evidence'" in keys
    assert "FROM custom_benchmark_task_members" in keys
    assert keys.endswith("ORDER BY task_keys.task_id ASC FOR UPDATE")
    assert custom.startswith(
        "SELECT custom_benchmark_task_members.benchmark_id, "
        "custom_benchmark_task_members.ordinal \nFROM"
    )
    assert custom.endswith(
        "ORDER BY custom_benchmark_task_members.benchmark_id ASC, "
        "custom_benchmark_task_members.ordinal ASC FOR UPDATE"
    )


@pytest.mark.asyncio
async def test_refresh_writes_counts_and_readiness_onto_custom_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A family only a custom benchmark holds gets its counts and readiness stored."""
    tid = uuid4()
    member = _member(tid)
    session = AsyncMock()
    session.scalars.side_effect = [
        _result([]),  # canonical member rows
        _result([member]),  # custom member rows
        _result([SimpleNamespace(task_id=tid)]),  # their tasks
        _result([]),  # stored viewer overrides
    ]
    session.execute.side_effect = [_result([]), SimpleNamespace(rowcount=1)]
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "t")]),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "audience_graded_counts",
        AsyncMock(side_effect=[{("o", "t"): (3, 2)}, {("o", "t"): (5, 4)}, {}]),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "run_readiness",
        AsyncMock(
            return_value={
                tid: SimpleNamespace(runnable=False, admission="private", reason="x")
            }
        ),
    )
    monkeypatch.setattr(
        canonical_task_counts, "_candidate_user_ids", AsyncMock(return_value=set())
    )

    await canonical_task_counts.refresh_canonical_task_counts(
        session, families=[("o", "t")]
    )

    assert (member.signed_in_run_count, member.signed_in_graded_trial_count) == (3, 2)
    assert (member.public_run_count, member.public_graded_trial_count) == (0, 0)
    assert member.run_readiness == {
        "runnable": False,
        "admission": "private",
        "reason": "x",
    }


@pytest.mark.asyncio
async def test_readiness_refresh_writes_custom_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task change refreshes the readiness its filled custom member rows store, and
    leaves a pending row for the refresh that fills its counts with it."""
    tid = uuid4()
    member = _member(tid)
    member.run_readiness = {"runnable": False, "admission": "pending", "reason": None}
    pending = _member(tid)
    session = AsyncMock()
    session.scalars.side_effect = [
        _result([]),
        _result([member, pending]),
        _result([SimpleNamespace(task_id=tid)]),
    ]
    session.execute.return_value = _result([])
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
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
    changed = await canonical_task_counts.refresh_canonical_member_readiness(
        session, [tid]
    )
    assert changed == 1
    assert member.run_readiness == {
        "runnable": True,
        "admission": "accepted",
        "reason": None,
    }
    assert pending.run_readiness is None


class _StartupSession:
    """An async session context that records each statement and returns no rows."""

    def __init__(self, seen: list[str]) -> None:
        """Record statements into *seen*."""
        self.seen = seen

    async def __aenter__(self) -> _StartupSession:
        """Enter the context."""
        return self

    async def __aexit__(self, *_args: object) -> bool:
        """Leave the context."""
        return False

    async def execute(self, statement: Any) -> MagicMock:
        """Record *statement* and return no rows."""
        self.seen.append(_sql(statement))
        result = MagicMock()
        result.scalars.return_value = _result([])
        result.rowcount = 0
        return result

    async def rollback(self) -> None:
        """Do nothing."""

    async def commit(self) -> None:
        """Do nothing."""


@pytest.mark.asyncio
async def test_startup_fills_due_custom_families_in_dated_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending custom families repair ten per transaction, locked like a dataset."""
    passes = AsyncMock(return_value=0)
    monkeypatch.setattr(canonical_task_counts, "run_startup_reconcile_pass", passes)
    order: list[str] = []
    locks = AsyncMock(side_effect=lambda *_a, **_k: order.append("rows"))
    families = AsyncMock(side_effect=lambda *_a, **_k: order.append("families"))

    async def refresh_families(*_args: object, **_kwargs: object) -> int:
        """Record the refresh and report two rows written."""
        order.append("refresh")
        return 2

    refresh = AsyncMock(side_effect=refresh_families)
    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", locks)
    monkeypatch.setattr(lock_order, "lock_families", families)
    monkeypatch.setattr(canonical_task_counts, "refresh_canonical_task_counts", refresh)
    monkeypatch.setattr(
        publication_ranking, "returned_fork_families", AsyncMock(return_value=set())
    )
    seen: list[str] = []
    await canonical_task_counts.refresh_all_canonical_task_counts(
        lambda: _StartupSession(seen)
    )
    assert passes.await_count == 2
    custom = passes.await_args_list[1].kwargs
    assert custom["lock_name"] == "ge.custom_member_counts.startup"
    drift = _sql(custom["drift_stmt"])
    assert "custom_benchmark_task_members.run_readiness IS NULL" in drift
    assert (
        "FLOOR((row_number() OVER (ORDER BY due_custom_families.org, "
        "due_custom_families.name) - 1) / 10) AS chunk"
    ) in drift

    repaired = await custom["repair"](Mock(), [["o", "t"], ["o", "u"]])
    assert repaired == 2
    assert order == ["rows", "families", "refresh"]
    refresh.assert_awaited_once_with(ANY, families={("o", "t"), ("o", "u")})


@pytest.mark.asyncio
async def test_startup_repairs_private_custom_families_as_private_datasets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each start repairs a custom family on the private datasets' conditions, as well
    as a pending one, so a filled row a missed refresh left behind is recounted."""
    passes = AsyncMock(return_value=0)
    monkeypatch.setattr(canonical_task_counts, "run_startup_reconcile_pass", passes)
    seen: list[str] = []
    await canonical_task_counts.refresh_all_canonical_task_counts(
        lambda: _StartupSession(seen)
    )
    canonical = _sql(passes.await_args_list[0].kwargs["drift_stmt"])
    private_tasks = canonical.split("\n SELECT DISTINCT ", 1)[0].removeprefix("WITH ")
    assert "trials.owner_only IS true" in private_tasks
    conditions = canonical.split(
        "\nWHERE canonical_dataset_task_members.run_readiness IS NULL OR ", 1
    )[1].rsplit(" ORDER BY", 1)[0]
    drift = _sql(passes.await_args_list[1].kwargs["drift_stmt"])
    assert private_tasks in drift
    assert (
        "WHERE custom_benchmark_task_members.run_readiness IS NULL OR "
        + conditions.replace(
            "canonical_dataset_task_members", "custom_benchmark_task_members"
        )
    ) in drift


@pytest.mark.asyncio
async def test_startup_runs_the_custom_pass_after_the_canonical_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing custom chunk raises only after the canonical pass and the orphan sweep
    have run, so the new pass cannot stop the work main already did."""
    seen: list[str] = []

    async def passes(*_args: object, lock_name: str, **_kwargs: object) -> int:
        """Record which startup pass ran, in line with the statements."""
        seen.append(f"pass {lock_name}")
        return 0

    monkeypatch.setattr(canonical_task_counts, "run_startup_reconcile_pass", passes)
    await canonical_task_counts.refresh_all_canonical_task_counts(
        lambda: _StartupSession(seen)
    )
    order = [
        "pass"
        if sql.startswith("pass ge.canonical")
        else "custom"
        if sql.startswith("pass ge.custom")
        else "private"
        if "canonical_dataset_task_members.dataset_id" in sql.split("\n")[0]
        else "sweep"
        if sql.startswith("DELETE FROM canonical_task_viewer_counts")
        else sql
        for sql in seen
    ]
    assert order == ["pass", "sweep", "custom"]


@pytest.mark.asyncio
async def test_startup_keeps_viewer_counts_of_custom_only_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The orphan sweep deletes a viewer row only when no member table holds its
    family, so custom-only overrides survive each start."""
    monkeypatch.setattr(
        canonical_task_counts, "run_startup_reconcile_pass", AsyncMock(return_value=0)
    )
    seen: list[str] = []
    await canonical_task_counts.refresh_all_canonical_task_counts(
        lambda: _StartupSession(seen)
    )
    sweep = seen[-1]
    assert sweep.startswith("DELETE FROM canonical_task_viewer_counts")
    assert "FROM canonical_dataset_task_members" in sweep
    assert "FROM custom_benchmark_task_members" in sweep


@pytest.mark.asyncio
async def test_role_change_leaves_custom_only_families_to_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An account's refresh counts families canonical members hold in its request, as
    before, and queues for the drain those only custom members hold, forks included."""
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "fork"), ("o", "kept")]),
    )
    locks = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "_lock_member_rows", locks)
    seen: list[str] = []
    results: Iterator[list[object]] = iter([[("o", "kept")], []])  # held, queue

    async def run(statement: Any) -> MagicMock:
        """Record *statement* and answer with the next result."""
        seen.append(_sql(statement))
        return _result(next(results))

    await canonical_task_counts.refresh_canonical_task_counts(
        SimpleNamespace(execute=run),
        families=[("o", "kept")],
        include_readiness=False,
        user_ids=["u"],
    )
    held, queue = seen
    assert held.startswith("SELECT DISTINCT canonical_dataset_task_members.org")
    assert queue.startswith(
        "INSERT INTO score_refresh_queue (task_org, task_name, queued_by_insert, "
        "drain_only) SELECT custom_only_families.org, custom_only_families.name, "
        "true AS anon_1, true AS anon_2 \nFROM (SELECT unnest(ARRAY['o']) AS org, "
        "unnest(ARRAY['fork']) AS name) AS custom_only_families"
    )
    pick = locks.await_args_list[0].args[1]
    locked = _sql(
        sa.select(CustomBenchmarkTaskMember).where(pick(CustomBenchmarkTaskMember))
    )
    assert "ARRAY['kept']" in locked
    assert "'fork'" not in locked


def test_run_keys_follow_runnable_to_rather_than_visible_to() -> None:
    """Run keys drop the returned fork, grant a member only through an edit share on a
    live benchmark, and cover custom members alone."""
    rows = " ".join(task_run_key_sql()[0].split())
    assert rows.startswith("CREATE FUNCTION task_run_key_rows(targets uuid[])")
    audience, held = rows.split("AS signed_in) audience", 1)
    assert "task_run_returns" not in audience
    assert "'bench:' ||" not in held
    assert (
        "UNION SELECT 'bench_edit:' || m.benchmark_id FROM custom_benchmark_tasks m "
        "JOIN custom_benchmarks b ON b.benchmark_id = m.benchmark_id "
        "WHERE NOT audience.signed_in "
        "AND t.generated_origin IS DISTINCT FROM 'unapproved' "
        "AND m.task_id = t.task_id "
        "AND b.archived_at IS NULL AND b.deletion_started_at IS NULL"
    ) in held
    assert rows.endswith(
        "WHERE t.task_id = ANY(targets) AND EXISTS (SELECT 1 FROM "
        "custom_benchmark_tasks c WHERE c.task_id = t.task_id) $$"
    )
    refresh = " ".join(task_run_key_sql()[1].split())
    lock = refresh.index(
        "PERFORM 1 FROM task_keys WHERE task_id = ANY(targets) "
        "AND key = 'audience:evidence' ORDER BY task_id FOR UPDATE"
    )
    assert lock < refresh.index("DELETE FROM task_run_keys k")
    triggers = task_run_key_sql()[2:]
    for table, _named, _columns in SOURCES:
        for event in ("insert", "delete", "update"):
            assert any(
                f"CREATE TRIGGER task_run_keys_{event} AFTER {event.upper()} ON {table}"
                in statement
                for statement in triggers
            )


def test_only_share_editors_get_bench_edit_keys_and_can_edit_is_watched() -> None:
    """`bench_edit:` goes to the non-operator roles `shared_task(edit=True)` grants,
    for edit shares only, and a `can_edit` change rewrites the holder's list."""
    function = permission_sql()[0]
    clause = function.split("'bench_edit:' || s.benchmark_id", 1)[1].split(")", 1)[0]
    assert "s.can_edit" in clause
    for role in Role:
        grants = role not in ADMIN_ROLES and edits_through_shares(
            Principal(user_id="", role=role)
        )
        assert (f"'{role.value}'" in clause) is grants
    assert (
        "custom_benchmark_shares",
        "SELECT r.user_id",
        ("benchmark_id", "user_id", "can_edit"),
    ) in PERMISSION_SOURCES


def _upgrade_statements() -> tuple[dict[str, Any], Mock]:
    """Run the STA-374 migration's upgrade against a mocked `op`."""
    migration = run_path(str(_VERSIONS / "20261204_custom_member_counts.py"))
    operations = Mock()
    operations.f = lambda name: name
    migration["upgrade"].__globals__["op"] = operations
    migration["upgrade"]()
    return migration, operations


def test_migration_matches_the_service_run_keys_and_account_keys() -> None:
    """Frozen run keys and account keys match the service, in install order, and the
    downgrade restores what the people directory revision installed."""
    migration, operations = _upgrade_statements()
    executed = [call.args[0] for call in operations.execute.call_args_list]
    run_keys = task_run_key_sql()
    shares = next(
        statement
        for statement in permission_sql()
        if statement.startswith(
            "CREATE FUNCTION user_permissions_custom_benchmark_shares("
        )
    )
    replaced = "CREATE OR REPLACE FUNCTION"
    assert migration["SOURCES"] == SOURCES
    assert executed == [
        migration["MEMBER_REFRESH"],
        run_keys[0],
        run_keys[1],
        migration["BACKFILL"],
        *run_keys[2:],
        migration["CATCH_UP"],
        permission_sql()[0].replace("CREATE FUNCTION", replaced, 1),
        shares.replace("CREATE FUNCTION", replaced, 1),
        "SELECT refresh_user_permissions(ARRAY(SELECT user_id FROM users))",
    ]
    people = run_path(str(_VERSIONS / "20261202_people_directory.py"))
    assert migration["PREVIOUS_KEYS"] == people["_KEYS"]
    added = {call.args[1].name for call in operations.add_column.call_args_list}
    assert added == {
        "signed_in_run_count",
        "signed_in_graded_trial_count",
        "public_run_count",
        "public_graded_trial_count",
        "run_readiness",
    }
    operations.create_index.assert_any_call(
        "ix_custom_benchmark_task_members_family",
        "custom_benchmark_task_members",
        ["org", "name"],
    )


def test_member_projection_carries_facts_read_before_the_prune() -> None:
    """The projection reads filled rows of the targets' families before its prune,
    fills rows left pending after the upsert, and queues families still pending."""
    migration, _operations = _upgrade_statements()
    refresh = migration["MEMBER_REFRESH"]
    carry = refresh.index("SELECT jsonb_agg(to_jsonb(f)) INTO carried")
    assert carry < refresh.index("DELETE FROM custom_benchmark_task_members m")
    assert "FROM canonical_dataset_task_members c" in refresh
    # Only targets a custom benchmark holds carry; a canonical-only update skips it.
    families = (
        "SELECT t.org, t.name FROM tasks t\n"
        "            JOIN custom_benchmark_tasks b ON b.task_id = t.task_id\n"
        "            WHERE t.task_id = ANY(targets))"
    )
    assert migration["_CARRY"].count(families) == 2
    upsert = refresh.index("created_at = EXCLUDED.created_at;")
    fill = refresh.index("UPDATE custom_benchmark_task_members m SET")
    queue = refresh.index("INSERT INTO score_refresh_queue")
    assert upsert < fill < queue
    assert "WHERE m.task_id = ANY(targets) AND m.run_readiness IS NULL" in refresh
    assert "SELECT DISTINCT m.org, m.name, true, true" in refresh
    assert "AND q.xact_id = txid_current()" in refresh
    projection = run_path(str(_VERSIONS / "20261204_custom_benchmark_task_members.py"))
    assert migration["PREVIOUS_MEMBER_REFRESH"] == projection["_REFRESH"]
    restored = (
        refresh.replace(migration["_CARRY"], "")
        .replace(migration["_FILL"], "")
        .replace("DECLARE carried jsonb;\n", "")
    )
    assert restored == projection["_REFRESH"]
