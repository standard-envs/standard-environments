"""A committed change reaches each benchmark whose ordinary readers' answer it can move,
by current state and stored dependencies, as debt settled by exact id (STA-878c)."""

import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_group_summary_support import _migration
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import visitors

from ge_api.db.base import Base
from ge_api.db.tables import (
    LeaderboardTotalsAudience,
    ReaderChangeAsk,
    ReaderChangeDebt,
)
from ge_api.services import (
    analyze_stats,
    benchmark_reader_totals,
    pass_timing,
    public_benchmarks,
    reader_changes,
)
from ge_api.services.analyze_rebuild import (
    RebuildPass,
    ask_owed_rebuilds,
    set_rebuild_starter,
)
from ge_api.services.benchmark_access import unapproved_group
from ge_api.services.benchmark_reader_totals import READER_WRITER_VERSION, ReaderState
from ge_api.services.reader_changes import drain_reader_asks, store_reader_debt
from ge_api.services.run_group_membership import MEMBERSHIP_TABLES

A, B, C = uuid4(), uuid4(), uuid4()
G1, G2 = uuid4(), uuid4()


class Result:
    """The rows a recorded statement returns, as the driver gives them."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        """Hold *rows*."""
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        """Every row."""
        return list(self._rows)

    def __iter__(self) -> Any:
        """Iterate the rows."""
        return iter(self._rows)


class Recording:
    """A session that records each statement with its binds and transaction edges, and
    answers a SELECT with the rows given for its first table."""

    def __init__(self, rows: dict[str, list[tuple[Any, ...]]]) -> None:
        """Answer each table's SELECT with *rows*."""
        self.rows = rows
        self.log: list[tuple[str, Any, Any]] = []

    async def execute(self, statement: Any, params: Any = None) -> Result:
        """Record *statement*; a SELECT gets its first table's rows."""
        self.log.append(("statement", statement, params))
        if isinstance(statement, sa.Select):
            first = next(iter(statement.get_final_froms()), None)
            return Result(self.rows.get(getattr(first, "name", ""), []))
        return Result([])

    @asynccontextmanager
    async def begin(self) -> Any:
        """Record the transaction's commit, or its rollback when the body raises."""
        self.log.append(("begin", None, None))
        try:
            yield self
        except BaseException:
            self.log.append(("rollback", None, None))
            raise
        self.log.append(("commit", None, None))

    def statements(self, kind: type) -> list[tuple[Any, Any]]:
        """Each recorded statement of *kind* with its binds."""
        return [(s, p) for event, s, p in self.log if isinstance(s, kind)]


def _factory(session: Recording) -> Any:
    """A sessionmaker handing out *session*."""

    @asynccontextmanager
    async def opened() -> Any:
        """Open *session*."""
        yield session

    return opened


def _binds(statement: Any) -> dict[str, Any]:
    """*statement*'s bound values, compiled as PostgreSQL runs it."""
    return statement.compile(dialect=postgresql.dialect()).params


def _target(statement: Any) -> str:
    """The table a DML statement writes."""
    return statement.table.name


def _ask(ask_id: int, **keys: Any) -> tuple[Any, ...]:
    """One `reader_change_asks` row as the router selects it."""
    return (
        ask_id,
        keys.get("benchmark_ids"),
        keys.get("group_ids"),
        keys.get("family_orgs"),
        keys.get("family_names"),
        keys.get("digests"),
        keys.get("everything", False),
    )


@pytest.fixture
def rebuilds(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """The rebuild asks the router makes, in place of the post-commit start."""
    asked = Mock()
    monkeypatch.setattr(reader_changes, "request_rebuilds", asked)
    monkeypatch.setattr(
        reader_changes, "returned_relatives", AsyncMock(return_value={})
    )
    monkeypatch.setattr(reader_changes, "_holdings", AsyncMock(return_value={}))
    return asked


async def test_a_membership_move_dirties_both_ends(
    rebuilds: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A launch row moved from G1 (A's, known only from A's stored answer) to G2 (B's
    now) leaves debt on A and B; each drain acknowledges exactly the asks it read."""
    # First drain: only ask 2, for C, is visible.
    first = Recording({"reader_change_asks": [_ask(2, benchmark_ids=[C])]})
    assert await drain_reader_asks(_factory(first)) == (True, False)
    [(insert, debts)] = first.statements(sa.Insert)
    [(delete, _)] = first.statements(sa.Delete)
    assert _target(insert) == "reader_change_debts"
    assert [(row["benchmark_id"], row["ask_id"]) for row in debts] == [(C, 2)]
    assert _target(delete) == "reader_change_asks"
    assert list(_binds(delete).values()) == [[2]]
    order = [s for _, s, _ in first.log if isinstance(s, sa.Insert | sa.Delete)]
    assert order == [insert, delete]
    [(update, _)] = first.statements(sa.Update)
    assert _target(update) == "analyze_reader_page_grants"
    params = _binds(update)
    assert params.pop("updating") is True
    assert list(params.values()) == [[C]]
    assert [event for event, _, _ in first.log][-1] == "commit"
    rebuilds.assert_called_once()
    assert set(rebuilds.call_args.args[1]) == {("benchmark", C)}

    # Second drain: ask 1 (the move) is visible; ask 3 commits after the read.
    second = Recording(
        {
            "reader_change_asks": [_ask(1, group_ids=[G1, G2])],
            "run_groups": [(G2, B)],
            "leaderboard_totals_audiences": [(A, [G1], []), (C, [], [])],
        }
    )
    rebuilds.reset_mock()
    assert await drain_reader_asks(_factory(second)) == (True, False)
    [(select, _)] = [
        (s, p)
        for s, p in second.statements(sa.Select)
        if any(table.name == "reader_change_asks" for table in s.get_final_froms())
    ]
    assert select.whereclause is None, "no watermark on the asks read"
    [(insert, debts)] = second.statements(sa.Insert)
    assert sorted((row["benchmark_id"], row["ask_id"]) for row in debts) == sorted(
        [(A, 1), (B, 1)]
    )
    [(delete, _)] = second.statements(sa.Delete)
    assert list(_binds(delete).values()) == [[1]]
    assert set(rebuilds.call_args.args[1]) == {("benchmark", A), ("benchmark", B)}

    # The reader step: a failed store keeps both debts; B's success acknowledges only
    # B's observed ask, never A's and never a range.
    monkeypatch.setattr(reader_changes, "lock_owners", AsyncMock())
    failing = Recording({"reader_change_debts": [(1, None, None)]})
    monkeypatch.setattr(
        reader_changes, "store_reader_totals", AsyncMock(side_effect=RuntimeError)
    )
    assert await store_reader_debt(_factory(failing), B) == RebuildPass(failed=True)
    assert failing.statements(sa.Delete) == []
    assert ("rollback", None, None) in failing.log

    rebuilds.reset_mock()
    stored = AsyncMock(return_value=True)
    monkeypatch.setattr(reader_changes, "store_reader_totals", stored)
    done = Recording({"reader_change_debts": [(1, None, None)]})
    assert await store_reader_debt(_factory(done), B) == RebuildPass()
    stored.assert_awaited_once_with(done, B, None)
    rebuilds.assert_not_called()
    [(delete, _)] = done.statements(sa.Delete)
    assert _target(delete) == "reader_change_debts"
    assert sorted(map(str, _binds(delete).values())) == sorted([str(B), "[1]"])


@pytest.mark.parametrize(
    ("owed", "families", "whole", "family_count"),
    [
        ([], None, 0, 0),
        ([(1, None, None)], None, 1, 0),
        ([(1, ["org"], ["f"])], {("org", "f")}, 0, 1),
    ],
)
async def test_reader_timing_reports_scope_after_commit(
    monkeypatch, owed, families, whole, family_count
):
    """A committed empty, whole or narrowed debt step reports its actual scope."""
    session = Recording({"reader_change_debts": owed})
    monkeypatch.setattr(reader_changes, "lock_owners", AsyncMock())
    monkeypatch.setattr(reader_changes, "_narrowed", AsyncMock(return_value=families))
    monkeypatch.setattr(reader_changes, "store_reader_totals", AsyncMock())
    with pass_timing.timed_pass("benchmark", B) as tally:
        result = await store_reader_debt(_factory(session), B)
    assert result == RebuildPass()
    assert [
        tally.counts["reader_whole"],
        tally.counts["reader_families"],
        tally.counts["reader_committed"],
    ] == [whole, family_count, 1]


async def test_reader_timing_does_not_claim_a_failed_commit(monkeypatch):
    """A transaction that fails while committing is never reported committed."""

    class FailedCommit(Recording):
        """A session whose transaction fails after the body completes."""

        @asynccontextmanager
        async def begin(self):
            """Raise at transaction exit."""
            yield self
            raise RuntimeError("commit failed")

    session = FailedCommit({"reader_change_debts": [(1, None, None)]})
    monkeypatch.setattr(reader_changes, "lock_owners", AsyncMock())
    monkeypatch.setattr(reader_changes, "store_reader_totals", AsyncMock())
    with pass_timing.timed_pass("benchmark", B) as tally:
        result = await store_reader_debt(_factory(session), B)
    assert result == RebuildPass(failed=True)
    assert tally.counts["reader_committed"] == 0


async def _routed(session: Recording) -> list[tuple[Any, ...]]:
    """Drain *session*'s asks and return each debt written, sorted."""
    assert await drain_reader_asks(_factory(session)) == (True, False)
    [(_, debts)] = session.statements(sa.Insert)
    return sorted(
        (row["benchmark_id"], row["ask_id"], row["family_orgs"], row["family_names"])
        for row in debts
    )


async def test_a_published_member_reaches_every_holder_of_its_family(
    rebuilds: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publishing C, or adding T to it, makes T public in every benchmark
    (`public_member`): C owes a whole rebuild; B, holding T's family, a narrow one."""
    t = ("org", "t")
    monkeypatch.setattr(
        reader_changes, "_holdings", AsyncMock(return_value={B: {t}, C: {t}})
    )
    session = Recording(
        {
            "reader_change_asks": [
                _ask(5, benchmark_ids=[C], family_orgs=["org"], family_names=["t"])
            ]
        }
    )

    assert await _routed(session) == sorted(
        [(B, 5, ["org"], ["t"]), (C, 5, None, None)]
    )


async def test_a_family_reaches_its_old_holder_through_the_stored_answer(
    rebuilds: Mock,
) -> None:
    """The D2 case: B's only reader attempt in H is gone with its slot, so no current
    holding names B; B's stored answer held H, so B still owes H."""
    session = Recording(
        {
            "reader_change_asks": [_ask(7, family_orgs=["org"], family_names=["h"])],
            "leaderboard_totals_audiences": [(B, [], ["org/h"]), (A, [], ["org/x"])],
        }
    )

    assert await _routed(session) == [(B, 7, ["org"], ["h"])]


async def test_a_returned_fork_reaches_its_parents_holder(
    rebuilds: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fork's runs count under its parent, so the parent's holder owes both."""
    fork, parent = ("org", "fork"), ("org", "parent")
    monkeypatch.setattr(
        reader_changes, "returned_relatives", AsyncMock(return_value={fork: {parent}})
    )
    monkeypatch.setattr(
        reader_changes, "_holdings", AsyncMock(return_value={B: {parent}})
    )
    session = Recording(
        {"reader_change_asks": [_ask(8, family_orgs=["org"], family_names=["fork"])]}
    )

    assert await _routed(session) == [(B, 8, ["org", "org"], ["fork", "parent"])]


async def test_a_parent_reaches_the_holder_of_its_returned_fork(
    rebuilds: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A returned fork is public while its parent is (`returned_fork`), so a change to
    the parent reaches a benchmark that holds only the fork."""
    fork, parent = ("org", "fork"), ("org", "parent")
    monkeypatch.setattr(
        reader_changes, "returned_relatives", AsyncMock(return_value={parent: {fork}})
    )
    monkeypatch.setattr(
        reader_changes, "_holdings", AsyncMock(return_value={B: {fork}})
    )
    session = Recording(
        {"reader_change_asks": [_ask(10, family_orgs=["org"], family_names=["parent"])]}
    )

    assert await _routed(session) == [(B, 10, ["org", "org"], ["fork", "parent"])]


async def test_a_held_family_depends_on_its_parents_and_its_forks() -> None:
    """A fork is public while its parent is, so the stored dependencies tie a held
    family both ways: matched on a fork they yield its parent, on a parent its forks."""
    session = Mock(
        scalars=AsyncMock(return_value=[]), execute=AsyncMock(return_value=[])
    )

    await benchmark_reader_totals.reader_dependencies(session, B)

    sql = " ".join(
        str(
            session.execute.call_args.args[0].compile(dialect=postgresql.dialect())
        ).split()
    )
    assert ") AS returned_pairs" in sql
    end = sql.index(") AS returned_pairs")
    pairs = sql[sql.rindex("FROM (", 0, end) + len("FROM (") : end]
    tied = set()
    for arm in pairs.removeprefix("SELECT ").split(" UNION SELECT "):
        selected, _, kept = arm.partition(" WHERE ")
        columns = [c.split(" AS ")[0] for c in selected.split(" FROM ")[0].split(", ")]
        key, related = columns[0], columns[2]
        # Each arm keeps the rows whose own key columns name a held family.
        assert kept.startswith(f"({key}, ")
        assert kept.endswith("IN (SELECT held.org, held.name FROM held)")
        tied.add((key.split(".")[0], related.split(".")[0]))
    # (table the held family matches, table its tied family comes from), both ways.
    assert tied == {("tasks", "task_run_returns"), ("task_run_returns", "tasks")}


async def test_a_failed_route_commits_no_debt_and_keeps_the_ask(rebuilds: Mock) -> None:
    """The asks' delete failing rolls back the debt written before it in the same
    transaction, and asks no rebuild."""

    class Failing(Recording):
        """Fails the asks' delete."""

        async def execute(self, statement: Any, params: Any = None) -> Result:
            """Raise on the delete."""
            if isinstance(statement, sa.Delete):
                raise RuntimeError("interrupted")
            return await super().execute(statement, params)

    session = Failing({"reader_change_asks": [_ask(9, benchmark_ids=[A])]})

    with pytest.raises(RuntimeError):
        await drain_reader_asks(_factory(session))

    assert [event for event, _, _ in session.log][-1] == "rollback"
    rebuilds.assert_not_called()


async def test_the_reader_step_narrows_only_a_covered_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Debt naming families narrows the rebuild only while the stored answer covers
    the owner's rows; a whole debt or an uncovered answer rebuilds whole."""
    manifest = {
        "writer_version": READER_WRITER_VERSION,
        "base_generation": 3,
        "replaced_keys": [],
        "replaced_rows": [],
    }
    states = AsyncMock(return_value={B: ReaderState(manifest, 3, {}, False)})
    monkeypatch.setattr(reader_changes, "reader_states", states)
    h = [(1, ["org"], ["h"]), (2, ["org"], ["g"])]

    assert await reader_changes._narrowed(Mock(), B, h) == {("org", "h"), ("org", "g")}
    assert await reader_changes._narrowed(Mock(), B, [*h, (3, None, None)]) is None
    states.return_value = {B: ReaderState(manifest, 4, {}, False)}
    assert await reader_changes._narrowed(Mock(), B, h) is None


async def test_a_start_pass_asks_each_benchmark_owing_debt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A benchmark whose debt outlived its workflow is started again at worker start,
    with no board mark."""
    monkeypatch.setattr(analyze_stats, "marked_owners", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        public_benchmarks, "behind_listings", AsyncMock(return_value=set())
    )
    session = Mock(scalars=AsyncMock(return_value=[B]))
    starter = AsyncMock()
    set_rebuild_starter(starter)
    try:
        assert await ask_owed_rebuilds(_factory(session)) == 1
    finally:
        set_rebuild_starter(None)

    starter.assert_awaited_once_with("benchmark", B, False)
    read = [
        call.args[0].get_final_froms()[0].name for call in session.scalars.mock_calls
    ]
    assert read == [
        "reader_change_debts",
        "analyze_model_stats",
        "leaderboard_totals_audiences",
    ]


@pytest.mark.parametrize("unbuilt", [([C], []), ([], [C])])
async def test_a_start_pass_asks_each_benchmark_with_an_unbuilt_reader_page(
    monkeypatch: pytest.MonkeyPatch,
    unbuilt: tuple[list[UUID], list[UUID]],
) -> None:
    """A missing Model or Standard page asks for a rebuild at worker startup."""
    monkeypatch.setattr(analyze_stats, "marked_owners", AsyncMock(return_value=set()))
    monkeypatch.setattr(
        public_benchmarks, "behind_listings", AsyncMock(return_value=set())
    )
    session = Mock(scalars=AsyncMock(side_effect=[[], *unbuilt]))
    starter = AsyncMock()
    set_rebuild_starter(starter)
    try:
        assert await ask_owed_rebuilds(_factory(session)) == 1
    finally:
        set_rebuild_starter(None)

    starter.assert_awaited_once_with("benchmark", C, False)
    sql = str(
        session.scalars.mock_calls[1].args[0].compile(dialect=postgresql.dialect())
    )
    # The Model step also needs a stored owner page.
    assert "analyze_model_stats.page IS NOT NULL" in sql
    assert "FROM leaderboard_totals_audiences" in sql
    assert "NOT (EXISTS (SELECT *" in sql
    assert "FROM analyze_reader_model_stats" in sql


def test_freshness_counts_the_reader_rows_of_its_own_manifest_only() -> None:
    """Every clause correlates to the one manifest read, and expected-vs-actual reader
    counts compare in one grouped full join with one unnest of `fresh_expected`."""
    statement = sa.select(reader_changes.reader_fresh(B)).compile(
        dialect=postgresql.dialect()
    )
    sql = str(statement)

    assert sql.count("leaderboard_totals_audiences AS fresh_manifest") == 1
    assert sql.count("AS fresh_expected(key, rows)") == 1
    assert "GROUP BY fresh_totals.task_key" in sql
    assert "FULL OUTER JOIN" in sql


def test_a_digest_ask_stales_only_a_benchmark_whose_totals_hold_that_digest() -> None:
    """A digest reaches only the benchmarks with totals in that configuration
    (ADR-0056), so another benchmark stays fresh while the ask waits (PR 4096)."""
    statement = str(
        sa.select(reader_changes.reader_fresh(B)).compile(dialect=postgresql.dialect())
    )

    assert "cardinality(fresh_ask.digests)" not in statement
    assert "leaderboard_task_totals AS fresh_digest" in statement
    assert "fresh_digest.owner_id = fresh_manifest.benchmark_id" in statement
    assert "fresh_digest.config_digest = ANY (fresh_ask.digests)" in statement


MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "services/api/migrations/versions/20261216_reader_change_asks.py"
)


def test_the_migration_captures_each_source_and_drops_on_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrade creates both FK-free tables, the manifest's columns and every source's
    capture on existing columns, truncate included; downgrade drops it all."""
    migration = _migration(MIGRATION)
    create, add, execute = Mock(), Mock(), Mock()
    monkeypatch.setattr(migration.op, "create_table", create)
    monkeypatch.setattr(migration.op, "add_column", add)
    monkeypatch.setattr(migration.op, "execute", execute)

    migration.upgrade()

    for call, model in zip(
        create.call_args_list, (ReaderChangeAsk, ReaderChangeDebt), strict=True
    ):
        name, *items = call.args
        table = sa.Table(name, sa.MetaData(), *items)
        assert name == model.__tablename__
        assert {c.name: (str(c.type), c.nullable) for c in table.c} == {
            c.name: (str(c.type), c.nullable) for c in model.__table__.c
        }
        assert not table.foreign_keys
    manifest = LeaderboardTotalsAudience.__table__.c
    assert [
        (c.args[0], c.args[1].name, str(c.args[1].type)) for c in add.mock_calls
    ] == [
        ("leaderboard_totals_audiences", name, str(manifest[name].type))
        for name in ("group_ids", "held_families")
    ]
    # Frozen copy of the registry, rendered exactly as the service renders it.
    assert migration.SOURCES == reader_changes.CAPTURE_SOURCES
    statements = [call.args[0] for call in execute.call_args_list]
    assert statements == list(reader_changes.capture_sql())
    sources = {table for table, *_ in migration.SOURCES}
    assert {table.__tablename__ for table in MEMBERSHIP_TABLES} <= sources
    # The totals build reads no metric value, and the drain writes one per projection.
    assert "trial_metric_values" not in sources
    for table, events, columns, _ in migration.SOURCES:
        read = set(Base.metadata.tables[table].c.keys())
        listed = columns.removeprefix("OF ").split(",")
        compared = read if columns == "*" else {name.strip() for name in listed}
        assert compared <= read, table
        assert set(events) <= {"I", "U", "D"}
        # A queue row or an outcome that changed in any read column asks.
        if table in ("score_refresh_queue", "trial_outcomes"):
            assert compared == read - {"projected_at"}, table
    # The bridge's whole-row compare means these columns; a new one must be decided.
    assert set(Base.metadata.tables["score_refresh_queue"].c.keys()) == {
        "queue_id",
        "task_org",
        "task_name",
        "job_id",
        "xact_id",
        "queued_by_insert",
        "drain_only",
        "queued_at",
        "failed_at",
        "last_error",
    }
    created = [s.split()[2] for s in statements if s.startswith("CREATE TRIGGER")]
    assert len(created) == len(set(created))
    assert all(f"reader_change_{table}_truncate" in created for table in sources)

    execute.reset_mock()
    drop_table, drop_column = Mock(), Mock()
    monkeypatch.setattr(migration.op, "drop_table", drop_table)
    monkeypatch.setattr(migration.op, "drop_column", drop_column)
    migration.downgrade()

    dropped = [call.args[0] for call in execute.call_args_list]
    made = [
        (s.split()[2], s.split("\n")[0].rsplit(" ON ", 1)[1])
        for s in statements
        if s.startswith("CREATE TRIGGER")
    ]
    for name, table in made:
        assert f"DROP TRIGGER IF EXISTS {name} ON {table}" in dropped
    for table in sources:
        assert f"DROP FUNCTION IF EXISTS capture_reader_change_{table}()" in dropped
    assert {c.args[1] for c in drop_column.call_args_list} == {
        "group_ids",
        "held_families",
    }
    assert {c.args[0] for c in drop_table.call_args_list} == {
        "reader_change_asks",
        "reader_change_debts",
    }


def test_capture_is_static_and_an_update_that_changes_nothing_calls_nothing() -> None:
    """Each source runs its own function with no dynamic SQL; an update fires per row
    only when a compared column moved, and an insert or delete with no rows returns."""
    statements = reader_changes.capture_sql()
    compared = {
        table: columns for table, _, columns, _ in reader_changes.CAPTURE_SOURCES
    }
    # Whole row where every column is compared; UPDATE OF only where no BEFORE trigger
    # assigns a compared column (ADR-0056 decision 9).
    assert {table for table, c in compared.items() if c == "*"} == {
        "score_refresh_queue"
    }
    assert {table for table, c in compared.items() if c[:3] == "OF "} == {
        "trial_outcomes"
    }
    for table, events, columns, _ in reader_changes.CAPTURE_SOURCES:
        function = f"capture_reader_change_{table}()"
        (body,) = [s for s in statements if s.startswith(f"CREATE FUNCTION {function}")]
        assert "EXECUTE" not in body, table
        assert "ELSIF EXISTS (SELECT FROM reader_rows) THEN" in body, table
        made = {
            s.split()[2]: " ".join(s.split())
            for s in statements
            if s.startswith("CREATE TRIGGER") and f" ON {table}\n" in s
        }
        assert set(made) == {
            f"reader_change_{table}_{verb}"
            for verb in ("insert", "update", "delete", "truncate")
            if verb[0].upper() in events + "T"
        }, table
        for name, trigger in made.items():
            assert trigger.endswith(f"EXECUTE FUNCTION {function}"), name
        listed = [name.strip() for name in columns.removeprefix("OF ").split(",")]
        old = ", ".join(f"OLD.{name}" for name in listed)
        new = ", ".join(f"NEW.{name}" for name in listed)
        named = (
            f"UPDATE OF {', '.join(listed)}" if columns.startswith("OF ") else "UPDATE"
        )
        moved = (
            "OLD IS DISTINCT FROM NEW"
            if columns == "*"
            else f"({old}) IS DISTINCT FROM ({new})"
        )
        if "U" in events:
            update = made[f"reader_change_{table}_update"]
            assert f"AFTER {named} ON {table} FOR EACH ROW WHEN ({moved})" in update
            assert "REFERENCING" not in update
        for event, side in (("insert", "NEW"), ("delete", "OLD")):
            if event[0].upper() in events:
                trigger = made[f"reader_change_{table}_{event}"]
                assert f"REFERENCING {side} TABLE AS reader_rows" in trigger
                assert "FOR EACH STATEMENT" in trigger


def test_an_approval_change_reaches_every_family_of_its_groups() -> None:
    """One member's mark hides its whole group (`unapproved_group`), so the `tasks`
    capture compares each task column that rule reads and asks by the task's groups."""
    read: dict[str, set[str]] = {}
    for column in visitors.iterate(unapproved_group()):
        if isinstance(column, sa.Column):
            table = getattr(column.table, "element", column.table)
            read.setdefault(table.name, set()).add(column.name)
    [(columns, keys)] = [
        (columns, keys)
        for table, _, columns, keys in reader_changes.CAPTURE_SOURCES
        if table == "tasks"
    ]

    assert read["tasks"] <= {name.strip() for name in columns.split(",")}
    [membership] = set(read) - {"tasks", "run_groups"}
    grouped = (
        rf"SELECT NULL::uuid, (\w+)\.group_id(?:, NULL::\w+)* FROM changed c"
        rf" JOIN {membership} \1 ON \1\.task_id = c\.task_id"
    )
    assert re.search(grouped, keys), keys
