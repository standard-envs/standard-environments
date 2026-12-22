"""A benchmark's ordinary readers get its committed groups through its own read context,
each differing family is replaced whole (STA-878a), and the drain stores it (878b)."""

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_group_summary_support import _migration
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    RunGroup,
)
from ge_api.services import benchmark_reader_totals, leaderboard_groups
from ge_api.services.benchmark_reader_totals import (
    ORDINARY_AUDIENCE,
    READER_WRITER_VERSION,
    ReaderState,
    covered,
    family_replacement,
    first_coverage_writes,
    reader_writes,
)
from ge_api.services.leaderboard_totals import TOTALS_COLUMNS, WRITER_VERSION
from ge_api.services.lock_order import LockOrderError

BENCHMARK = uuid4()
#: The owner's stored key, and the ordinary readers' rows of the same benchmark.
OWNER = ("benchmark", BENCHMARK, "")
READER = ("benchmark", BENCHMARK, ORDINARY_AUDIENCE)
F, G, H = ("org", "f"), ("org", "g"), ("org", "h")
START = datetime(2026, 12, 1, tzinfo=UTC)
CONFIG = {"model_name": "m", "harness": "codex", "reasoning_effort": "high"}


def _row(family: str, *roots: int, owner=OWNER, **given: Any) -> dict[str, Any]:
    """One totals row of *family* holding one solved attempt per run root in *roots*,
    shaped as `totals_select` writes it."""
    trials = [UUID(int=root) for root in roots]
    name = family.split("/")[1]
    row: dict[str, Any] = {
        "owner_kind": owner[0],
        "owner_id": owner[1],
        "creator": owner[2],
        "round_pool": "pool",
        "config_digest": "d1",
        "task_key": family,
        "config": CONFIG,
        "attempts": len(roots),
        "successes": len(roots),
        "rewards": [1.0] * len(roots),
        "solved": [True] * len(roots),
        "trial_ids": trials,
        "root_trial_ids": trials,
        "order_started_at": [START + timedelta(minutes=root) for root in roots],
        "root_agent_job_ids": [UUID(int=1000 + root) for root in roots],
        "root_finished_at": [START + timedelta(minutes=root + 1) for root in roots],
        "task_ids": [UUID(int=9)] * len(roots),
        "ran_task_ids": [UUID(int=9)] * len(roots),
        "task_orgs": ["org"] * len(roots),
        "family_names": [name] * len(roots),
        "executed_versions": [1] * len(roots),
        "task_digests": ["sha"] * len(roots),
        "task_names": [name] * len(roots),
        "job_ids": [UUID(int=2000 + root) for root in roots],
        "judges": [{"backend": "claude", "effort": "high"}] * len(roots),
        "writer_version": 3,
        **given,
    }
    assert list(row) == list(TOTALS_COLUMNS)
    return row


def _join(group: Any) -> str:
    """The name a group join reads its run group under."""
    return group.__tablename__ if group is RunGroup else sa.inspect(group).name


def test_a_private_grant_reaches_a_committed_group_the_campaign_scope_does_not(
    monkeypatch,
):
    """The readers' scope opens the benchmark's committed groups through its own read
    context at every group join; the campaign's leaves only a published one open."""
    groups: list[tuple[Any, str, Any]] = []
    tasks: list[tuple[Any, Any]] = []
    shared, visible = (
        leaderboard_groups.shared_group,
        leaderboard_groups.task_visible_to,
    )

    def group_read(principal, group=RunGroup, *, benchmark_id=None):
        """Record the audience and context of one group join."""
        groups.append((principal, _join(group), benchmark_id))
        return shared(principal, group, benchmark_id=benchmark_id)

    def task_read(principal, *, benchmark_id=None):
        """Record the audience and context of the newer-version read."""
        tasks.append((principal, benchmark_id))
        return visible(principal, benchmark_id=benchmark_id)

    monkeypatch.setattr(leaderboard_groups, "shared_group", group_read)
    monkeypatch.setattr(leaderboard_groups, "task_visible_to", task_read)

    leaderboard_groups.group_evidence(leaderboard_groups.reader_group_scope(BENCHMARK))
    reader, reader_tasks = set(groups), set(tasks)
    groups.clear()
    tasks.clear()
    leaderboard_groups.group_evidence(leaderboard_groups.shared_group_scope(BENCHMARK))

    joins = ("run_groups", "scored_group")
    assert reader == {(None, join, BENCHMARK) for join in joins}
    assert set(groups) == {(None, join, None) for join in joins}
    assert reader_tasks == set(tasks) == {(None, BENCHMARK)}


class _Session:
    """Answers the totals table's read with the owner's stored rows and any other read
    with the readers' rows, keeping each statement."""

    def __init__(self, base: list[dict], reader: list[dict]) -> None:
        """Hold the rows each read answers."""
        self.base, self.reader = base, reader
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> Any:
        """Record *statement* and answer its rows as mappings."""
        self.statements.append(statement)
        stored = LeaderboardTaskTotals.__table__ in statement.get_final_froms()
        rows = self.base if stored else self.reader
        return SimpleNamespace(mappings=lambda: iter(rows))


#: The criteria selecting the owner's stored rows, each SQL beside the value it binds.
OWNER_ROWS = [
    ("leaderboard_task_totals.owner_kind = %(owner_kind_1)s", "benchmark"),
    ("leaderboard_task_totals.owner_id = %(owner_id_1)s::UUID", BENCHMARK),
    ("leaderboard_task_totals.creator = %(creator_1)s", ""),
]
F_G_H = ["org/f", "org/g", "org/h"]
#: The groups and held families a stored answer depends on (STA-878c).
READ_GROUPS = [UUID(int=77)]
HELD = ["org/f", "org/held"]


def _criteria(statement: Any) -> list[tuple[str, Any]]:
    """Each WHERE criterion of *statement* as its SQL beside the one value it binds."""
    found = []
    for criterion in statement.whereclause.clauses:
        compiled = criterion.compile(dialect=postgresql.dialect())
        (value,) = compiled.params.values()
        found.append((str(compiled), value))
    return found


def _projection(monkeypatch) -> tuple[list[tuple], object]:
    """Record the readers' scope and totals build; the build is one select."""
    built: list[tuple] = []
    scope = object()

    def reader_scope(benchmark_id):
        """Record the benchmark whose readers' scope is built."""
        built.append(("scope", benchmark_id))
        return scope

    def totals(read, owner, families):
        """Record the scope, owner and families the projection totals."""
        built.append(("totals", read, owner, families))
        return [sa.select(sa.literal(1))]

    monkeypatch.setattr(benchmark_reader_totals, "reader_group_scope", reader_scope)
    monkeypatch.setattr(benchmark_reader_totals, "scope_totals", totals)
    monkeypatch.setattr(
        benchmark_reader_totals,
        "reader_dependencies",
        AsyncMock(return_value=(READ_GROUPS, HELD)),
    )
    return built, scope


async def test_the_reader_loses_f_and_gains_h(monkeypatch):
    """The owner holds F={a,b} and G={c}, the readers G={c} and H={d}: F and H are
    replaced, F with no rows and H with d alone, and G keeps the owner's row."""
    built, scope = _projection(monkeypatch)
    a, b, c, d = 1, 2, 3, 4
    base = [_row("org/f", a, b), _row("org/g", c)]
    reader = [_row("org/g", c, owner=READER), _row("org/h", d, owner=READER)]
    session = _Session(base, reader)

    found = await benchmark_reader_totals.reader_replacement(
        session, BENCHMARK, {F, G, H}
    )

    assert found.compared == {"org/f", "org/g", "org/h"}
    assert found.families == {"org/f": (), "org/h": (reader[1],)}
    assert built == [("scope", BENCHMARK), ("totals", scope, READER, {F, G, H})]
    named = ("leaderboard_task_totals.task_key = ANY (%(param_1)s::TEXT[])", F_G_H)
    assert _criteria(session.statements[0]) == [*OWNER_ROWS, named]


async def test_a_whole_benchmark_compares_every_family_either_side_holds(monkeypatch):
    """With no families named, the owner's whole stored scope is read and each family
    found on either side is compared."""
    built, scope = _projection(monkeypatch)
    session = _Session([_row("org/f", 1)], [_row("org/h", 2, owner=READER)])

    found = await benchmark_reader_totals.reader_replacement(session, BENCHMARK)

    assert found.compared == {"org/f", "org/h"}
    assert set(found.families) == {"org/f", "org/h"}
    assert built[1] == ("totals", scope, READER, None)
    assert _criteria(session.statements[0]) == OWNER_ROWS


def test_a_different_retained_root_replaces_a_family_whose_totals_agree():
    """A tie kept another root: attempts and successes agree, the evidence does not."""
    found = family_replacement([_row("org/g", 3)], [_row("org/g", 5, owner=READER)])

    assert set(found.families) == {"org/g"}


def test_attempt_order_and_value_types_replace_a_family():
    """The same attempts in another order, or a judge value of another type, differ."""
    first, second = _row("org/f", 1, 2), _row("org/g", 3, judges=[{"score": 1}])
    reordered = _row(
        "org/f", 2, 1, owner=READER, order_started_at=first["order_started_at"]
    )
    retyped = _row("org/g", 3, owner=READER, judges=[{"score": True}])

    found = family_replacement([first, second], [reordered, retyped])

    assert set(found.families) == {"org/f", "org/g"}


def test_storage_columns_and_key_order_never_replace_a_family():
    """Where a row is stored, its writer version and a judge's key order are not what
    it holds, so such a family is the owner's."""
    owner = _row("org/f", 1, judges=[{"backend": "claude", "effort": "high"}])
    reader = _row(
        "org/f",
        1,
        owner=("benchmark", uuid4(), ORDINARY_AUDIENCE),
        writer_version=2,
        judges=[{"effort": "high", "backend": "claude"}],
    )

    found = family_replacement([owner], [reader])

    assert found.compared == {"org/f"} and found.families == {}


def test_a_named_family_empty_on_both_sides_is_compared_and_kept():
    """A family the caller names that neither side holds is compared and needs no
    replacement, so a later writer can drop an old one."""
    found = family_replacement([], [], ["org/gone"])

    assert found.compared == {"org/gone"} and found.families == {}


#: The revision that adds the audience manifests and the owner generation (STA-878b).
AUDIENCE_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261216_leaderboard_totals_audiences.py"
)


def _manifest(
    generation: int = 1,
    base: int = 0,
    replaced: dict[str, int] | None = None,
    families: list[str] | None = None,
    version: int = READER_WRITER_VERSION,
) -> dict[str, Any]:
    """A reader audience row as `leaderboard_totals_audiences` holds it."""
    replaced = {"org/h": 1} if replaced is None else replaced
    return {
        "benchmark_id": BENCHMARK,
        "audience": ORDINARY_AUDIENCE,
        "generation": generation,
        "base_generation": base,
        "families": sorted(replaced) if families is None else families,
        "replaced_keys": sorted(replaced),
        "replaced_rows": [replaced[key] for key in sorted(replaced)],
        "writer_version": version,
        "group_ids": READ_GROUPS,
        "held_families": sorted(
            {*HELD, *(sorted(replaced) if families is None else families)}
        ),
    }


def _owner_generation(generation: int) -> dict[str, Any]:
    """The owner's row, whose generation the trigger raises on each owner write."""
    return {**_manifest(generation=generation, replaced={}), "audience": ""}


class _Store:
    """One drain transaction for the benchmark: answers its audience rows, the owner's
    stored rows and the readers' projection, and keeps each write in order."""

    def __init__(
        self,
        base: list[dict],
        reader: list[dict],
        audiences: list[dict] = (),  # type: ignore[assignment]
        *,
        gone: bool = False,
        fail: str | None = None,
        reader_pages: set[UUID] = frozenset(),  # type: ignore[assignment]
    ) -> None:
        """Hold the rows each read answers; a write *fail* names, as its table or as its
        kind and table (`"insert leaderboard_totals_audiences"`), raises."""
        self.base, self.reader, self.audiences = base, reader, list(audiences)
        self.gone, self.fail = gone, fail
        self.reader_pages = set(reader_pages)
        self.scalar_sql: list[str] = []
        self.writes: list[tuple[str, str, Any]] = []

    async def scalars(self, statement: Any) -> list[UUID]:
        """Record the batched reader-page query and return seeded reader-page owners."""
        self.scalar_sql.append(
            str(
                statement.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
        )
        return sorted(self.reader_pages)

    async def get(self, entity: Any, key: Any) -> Any:
        """The benchmark row, unless it is gone."""
        return None if self.gone else SimpleNamespace(benchmark_id=key)

    @asynccontextmanager
    async def begin_nested(self):
        """A savepoint that drops the writes made inside it when it raises."""
        kept = len(self.writes)
        try:
            yield
        except Exception:
            del self.writes[kept:]
            raise

    async def execute(self, statement: Any, params: Any = None) -> Any:
        """Record a write, or answer a read with the rows of the table it reads."""
        if isinstance(statement, sa.Insert | sa.Delete | sa.Update):
            table = statement.table.name
            kind = type(statement).__name__.lower()
            if self.fail in (table, f"{kind} {table}"):
                raise RuntimeError("interrupted")
            self.writes.append((kind, table, statement if params is None else params))
            return SimpleNamespace()
        froms = statement.get_final_froms()
        if LeaderboardTotalsAudience.__table__ in froms:
            rows = self.audiences
        elif LeaderboardTaskTotals.__table__ in froms:
            rows = self.base
        else:
            rows = self.reader
        return SimpleNamespace(mappings=lambda: iter(rows))


def _stamp(statement: Any) -> dict[str, Any]:
    """The values an audience upsert writes, by column."""
    params = statement.compile(dialect=postgresql.dialect()).params
    columns = LeaderboardTotalsAudience.__table__.c.keys()
    return {name: params[name] for name in columns if name in params}


def _counts(rows: list[dict]) -> dict[str, int]:
    """The readers' rows per family, as stored."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["task_key"]] = counts.get(row["task_key"], 0) + 1
    return counts


async def test_a_rowless_owner_with_one_reader_attempt_stores_complete_coverage(
    monkeypatch,
):
    """The owner holds no rows and no generation yet and its readers one attempt in H:
    H is replaced by that row alone, and the stamp on generation 0 covers it."""
    _projection(monkeypatch)
    d = _row("org/h", 4, owner=READER)
    session = _Store(base=[], reader=[d])

    await benchmark_reader_totals.store_reader_totals(session, BENCHMARK, None)

    dropped, inserted, stamped = session.writes
    assert dropped[:2] == ("delete", "leaderboard_task_totals")
    assert _criteria(dropped[2]) == [
        *OWNER_ROWS[:2],
        ("leaderboard_task_totals.creator = %(creator_1)s", ORDINARY_AUDIENCE),
    ]
    assert inserted == ("insert", "leaderboard_task_totals", [d])
    assert stamped[:2] == ("insert", "leaderboard_totals_audiences")
    manifest = _stamp(stamped[2])
    assert manifest == _manifest()
    assert covered(ReaderState(manifest, 0, _counts(inserted[2]), stale_owner=False))


async def test_an_interrupted_rewrite_cannot_cover_the_new_owner_rows(
    monkeypatch, caplog
):
    """The owner was rewritten, raising its generation to 1, and the readers' write
    failed: that is logged, the drain goes on, and the old manifest covers nothing."""
    _projection(monkeypatch)
    old = _manifest()
    session = _Store(
        base=[_row("org/f", 1)],
        reader=[_row("org/h", 4, owner=READER)],
        audiences=[_owner_generation(1), old],
        fail="insert leaderboard_totals_audiences",
    )
    other = uuid4()
    stored = AsyncMock(side_effect=benchmark_reader_totals.store_reader_totals)
    monkeypatch.setattr(benchmark_reader_totals, "store_reader_totals", stored)

    with caplog.at_level(logging.WARNING, logger=benchmark_reader_totals.logger.name):
        await benchmark_reader_totals.store_readers(
            session, {BENCHMARK: None, other: {H}}
        )

    assert [call.args[1] for call in stored.await_args_list] == sorted(
        [BENCHMARK, other]
    )
    assert {call.args[1]: call.args[2] for call in stored.await_args_list} == {
        BENCHMARK: None,
        other: {H},
    }
    ((kind, table, statement),) = session.writes
    assert (kind, table) == ("update", "leaderboard_totals_audiences")
    assert _uncovered(statement) == (sorted([BENCHMARK, other]), -1)
    assert (
        f"leaderboard reader totals failed benchmark={BENCHMARK} "
        "type=RuntimeError error=interrupted"
    ) in caplog.messages
    before = ReaderState(old, 0, {"org/h": 1}, stale_owner=False)
    assert covered(before)
    assert not covered(replace(before, owner_generation=1))


def _uncovered(statement: Any) -> tuple[list[UUID], int]:
    """The benchmarks an uncovering update names and the base generation it sets."""
    (named, audience) = _criteria(statement)
    assert audience == (
        "leaderboard_totals_audiences.audience = %(audience_1)s",
        ORDINARY_AUDIENCE,
    )
    params = statement.compile(dialect=postgresql.dialect()).params
    return named[1], params["base_generation"]


async def test_a_failed_write_of_a_covered_reader_its_owner_kept_uncovers_it(
    monkeypatch, caplog
):
    """A rowless owner's readers are covered and the drain narrows them with no owner
    write, so no generation moves: a failed write marks the manifest uncovered."""
    _projection(monkeypatch)
    session = _Store(
        base=[],
        reader=[_row("org/h", 4, owner=READER)],
        audiences=[_manifest()],
        fail="leaderboard_task_totals",
    )

    with caplog.at_level(logging.WARNING, logger=benchmark_reader_totals.logger.name):
        await benchmark_reader_totals.store_readers(session, {BENCHMARK: {H}})

    ((kind, table, statement),) = session.writes
    assert (kind, table) == ("update", "leaderboard_totals_audiences")
    assert _uncovered(statement) == ([BENCHMARK], -1)
    manifest = _manifest(base=-1)
    assert not covered(ReaderState(manifest, 0, {"org/h": 1}, stale_owner=False))


async def test_a_failed_uncovering_fails_the_drain(monkeypatch):
    """A covered reader's write fails and so does the stamp marking it uncovered: the
    error propagates, so no commit can keep a manifest that still covers."""
    _projection(monkeypatch)
    session = _Store(
        base=[],
        reader=[_row("org/h", 4, owner=READER)],
        audiences=[_manifest()],
        fail="leaderboard_totals_audiences",
    )

    with pytest.raises(RuntimeError, match="interrupted"):
        await benchmark_reader_totals.store_readers(session, {BENCHMARK: {H}})

    assert session.writes == []


async def test_a_holder_never_read_and_never_written_is_uncovered_and_no_other():
    """A failed state read leaves the drain unable to tell a covered holder: each one it
    did not write is marked uncovered, and one it wrote keeps its fresh manifest."""
    other = uuid4()
    session = _Store(base=[], reader=[], audiences=[])
    stored = AsyncMock(return_value=True)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(benchmark_reader_totals, "store_reader_totals", stored)
        await benchmark_reader_totals.store_readers(
            session, {BENCHMARK: None}, unread=[BENCHMARK, other]
        )

    stored.assert_awaited_once_with(session, BENCHMARK, None)
    ((kind, table, statement),) = session.writes
    assert (kind, table) == ("update", "leaderboard_totals_audiences")
    assert _uncovered(statement) == ([other], -1)


def test_first_coverage_writes_distinguishes_uncovered_unread_and_covered():
    """Uncovered and unread whole writes are eligible; covered empty owners are not."""
    cov = ReaderState(_manifest(), 0, {"org/h": 1}, stale_owner=False)
    empty_cov = ReaderState(_manifest(replaced={}), 0, {}, stale_owner=False)
    assert covered(empty_cov)
    uncov = ReaderState(_manifest(base=-1), 0, {"org/h": 1}, stale_owner=False)
    missing = ReaderState(None, 0, {}, stale_owner=False)
    b_missing, b_uncov, b_unread, b_empty_cov, b_cov_whole, b_narrow = (
        uuid4() for _ in range(6)
    )

    found = first_coverage_writes(
        {
            b_missing: missing,
            b_uncov: uncov,
            # b_unread absent (e.g. states_before failed -> conservative ask on whole).
            b_empty_cov: empty_cov,
            b_cov_whole: cov,
            b_narrow: cov,
        },
        {
            b_missing: None,
            b_uncov: None,
            b_unread: None,
            b_empty_cov: None,
            b_cov_whole: None,
            b_narrow: {H},
        },
    )

    assert found == {b_missing, b_uncov, b_unread}


async def test_store_readers_batches_exists_asks_first_coverage_and_skips_orphans(
    monkeypatch,
):
    """Live writes ask on first coverage or stored pages; orphans and failures skip."""
    b_first, b_stored, b_plain, b_gone, b_fail = sorted(uuid4() for _ in range(5))
    session = _Store(base=[], reader=[], audiences=[], reader_pages={b_stored})
    asks = Mock()

    async def fake_store(_s: Any, benchmark_id: UUID, _fams: Any) -> bool:
        """Simulate live writes, deleted orphan returning False, and a failing write."""
        if benchmark_id == b_fail:
            raise RuntimeError("boom")
        return benchmark_id != b_gone

    monkeypatch.setattr(benchmark_reader_totals, "store_reader_totals", fake_store)
    monkeypatch.setattr(benchmark_reader_totals, "request_rebuilds", asks)

    await benchmark_reader_totals.store_readers(
        session,
        {
            b_first: None,
            b_stored: {H},
            b_plain: {H},
            b_gone: None,
            b_fail: None,
        },
        first_coverage={b_first, b_gone, b_fail},
    )

    # Failed write is marked uncovered; deleted orphan is neither uncovered nor asked.
    ((kind, table, statement),) = session.writes
    assert (kind, table) == ("update", "leaderboard_totals_audiences")
    assert _uncovered(statement) == ([b_fail], -1)
    # One batched UNION checks Model and Standard reader tables for remaining writes.
    assert len(session.scalar_sql) == 1
    sql = session.scalar_sql[0]
    assert "analyze_reader_model_stats" in sql
    assert "analyze_reader_group_stats" in sql
    assert str(b_stored) in sql and str(b_plain) in sql
    assert str(b_first) not in sql and str(b_gone) not in sql and str(b_fail) not in sql
    asks.assert_called_once_with(
        session,
        [("benchmark", bid) for bid in sorted([b_first, b_stored])],
        cause="reader_totals",
    )


async def test_store_reader_gap_skips_ask_when_benchmark_is_gone(monkeypatch):
    """Deleted-benchmark orphan cleanup during backfill emits no rebuild ask."""
    asks = Mock()
    uncov = ReaderState(_manifest(base=-1), 0, {}, stale_owner=False)
    monkeypatch.setattr(
        benchmark_reader_totals,
        "reader_states",
        AsyncMock(return_value={BENCHMARK: uncov}),
    )
    monkeypatch.setattr(
        benchmark_reader_totals, "store_reader_totals", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(benchmark_reader_totals, "request_rebuilds", asks)
    session = SimpleNamespace()

    assert (
        await benchmark_reader_totals._store_reader_gap(
            session, ("benchmark", BENCHMARK, ORDINARY_AUDIENCE)
        )
        is True
    )
    asks.assert_not_called()


async def test_store_readers_isolates_lookup_failure_and_falls_back_conservatively(
    monkeypatch, caplog
):
    """A reader-page lookup error rolls back its savepoint and asks all remaining."""
    b_first, b_other = sorted(uuid4() for _ in range(2))
    session = _Store(base=[], reader=[], audiences=[])
    session.scalars = AsyncMock(side_effect=RuntimeError("lookup failed"))  # type: ignore[method-assign]
    asks = Mock()
    monkeypatch.setattr(
        benchmark_reader_totals, "store_reader_totals", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(benchmark_reader_totals, "request_rebuilds", asks)

    with caplog.at_level(logging.WARNING, logger=benchmark_reader_totals.logger.name):
        await benchmark_reader_totals.store_readers(
            session, {b_first: None, b_other: {H}}, first_coverage={b_first}
        )

    assert (
        "leaderboard reader totals failed reader_pages "
        "type=RuntimeError error=lookup failed"
    ) in caplog.messages
    asks.assert_called_once_with(
        session,
        [("benchmark", bid) for bid in sorted([b_first, b_other])],
        cause="reader_totals",
    )


async def test_store_readers_propagates_lock_order_error_from_lookup(monkeypatch):
    """A LockOrderError inside the reader-page lookup is never swallowed."""
    session = _Store(base=[], reader=[], audiences=[])
    session.scalars = AsyncMock(side_effect=LockOrderError("bad order"))  # type: ignore[method-assign]
    monkeypatch.setattr(
        benchmark_reader_totals, "store_reader_totals", AsyncMock(return_value=True)
    )

    with pytest.raises(LockOrderError, match="bad order"):
        await benchmark_reader_totals.store_readers(session, {BENCHMARK: {H}})


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, True),
        ({"manifest": None}, False),
        ({"manifest": _manifest(version=READER_WRITER_VERSION - 1)}, False),
        ({"owner_generation": 2}, False),
        ({"rows": {}}, False),
        ({"rows": {"org/h": 2}}, False),
        ({"rows": {"org/h": 1, "org/g": 1}}, False),
        ({"stale_owner": True}, False),
        ({"manifest": _manifest(replaced={"org/h": 1, "org/f": 0})}, True),
    ],
    ids=[
        "stamped",
        "no-manifest",
        "older-writer",
        "owner-moved",
        "missing-row",
        "extra-row",
        "stray-family",
        "older-owner-row",
        "empty-replacement",
    ],
)
def test_covered_needs_every_part_of_the_stamp(change, expected):
    """An answer covers its owner rows only when stamped by this writer on the owner's
    current generation, with exactly the rows it expects and no older owner row."""
    state = ReaderState(_manifest(), 0, {"org/h": 1}, stale_owner=False)

    assert covered(replace(state, **change)) is expected


async def test_a_narrowed_rewrite_merges_into_the_manifest(monkeypatch):
    """Rewriting G and F keeps H's replacement, adds G's, drops F's now that the
    readers' F equals the owner's, and leaves out a named family neither side holds."""
    _projection(monkeypatch)
    old = _manifest(generation=4, base=6, replaced={"org/f": 0, "org/h": 1})
    old["families"] = ["org/f", "org/g", "org/h"]
    session = _Store(
        base=[_row("org/f", 1), _row("org/g", 3)],
        reader=[_row("org/f", 1, owner=READER), _row("org/g", 5, owner=READER)],
        audiences=[_owner_generation(7), old],
    )

    await benchmark_reader_totals.store_reader_totals(
        session, BENCHMARK, {F, G, ("org", "gone")}
    )

    dropped, inserted, stamped = session.writes
    assert _criteria(dropped[2])[-1] == (
        "leaderboard_task_totals.task_key = ANY (%(param_1)s::TEXT[])",
        ["org/f", "org/g", "org/gone"],
    )
    assert inserted[2] == [session.reader[1]]
    manifest = _stamp(stamped[2])
    assert manifest["families"] == ["org/f", "org/g", "org/h"]
    replaced = zip(manifest["replaced_keys"], manifest["replaced_rows"], strict=True)
    assert dict(replaced) == {
        "org/g": 1,
        "org/h": 1,
    }
    assert (manifest["generation"], manifest["base_generation"]) == (5, 7)


async def test_a_gone_benchmark_keeps_no_reader_rows_or_manifest(monkeypatch):
    """Once the benchmark row is gone its readers' rows and audience rows are deleted
    and nothing is built or stamped."""
    built, _ = _projection(monkeypatch)
    session = _Store(base=[], reader=[_row("org/h", 4, owner=READER)], gone=True)

    await benchmark_reader_totals.store_reader_totals(session, BENCHMARK, None)

    assert [write[:2] for write in session.writes] == [
        ("delete", "leaderboard_task_totals"),
        ("delete", "leaderboard_totals_audiences"),
    ]
    assert built == []


def test_each_holder_is_rewritten_narrowed_whole_or_left():
    """Whole under a whole owner, narrowed when covered; uncovered, whole under a
    narrowed owner, and left to the start pass under an untouched one."""
    ids = sorted(uuid4() for _ in range(5))
    good = ReaderState(_manifest(), 0, {"org/h": 1}, stale_owner=False)
    bad = replace(good, manifest=None)
    before = dict(zip(ids, [good, good, bad, good, bad], strict=True))
    holders = {benchmark: {F} for benchmark in ids}
    rewritten = {ids[0]: True, ids[1]: False, ids[2]: False}

    assert reader_writes(before, holders, rewritten) == {
        ids[0]: None,
        ids[1]: {F},
        ids[2]: None,
        ids[3]: {F},
    }


async def test_reader_states_reads_each_benchmark_once():
    """One read of the audience rows and one of the totals give each benchmark its
    manifest, owner generation, readers' rows per family and any older owner row."""
    first, second, third = sorted(uuid4() for _ in range(3))
    audiences = [
        {**_owner_generation(3), "benchmark_id": first},
        {**_manifest(base=3), "benchmark_id": first},
        {**_owner_generation(2), "benchmark_id": second},
    ]
    totals = [
        {"owner_id": first, "creator": ORDINARY_AUDIENCE, "task_key": "org/h"}
        | {"rows": 1, "oldest": WRITER_VERSION},
        {"owner_id": first, "creator": "", "task_key": "org/f"}
        | {"rows": 2, "oldest": WRITER_VERSION},
        {"owner_id": second, "creator": "", "task_key": "org/f"}
        | {"rows": 1, "oldest": WRITER_VERSION - 1},
    ]
    session = _Store(base=totals, reader=[], audiences=audiences)
    session.execute = AsyncMock(side_effect=session.execute)

    states = await benchmark_reader_totals.reader_states(
        session, [third, second, first]
    )

    assert session.execute.await_count == 2
    assert states == {
        first: ReaderState(audiences[1], 3, {"org/h": 1}, stale_owner=False),
        second: ReaderState(None, 2, {}, stale_owner=True),
        third: ReaderState(None, 0, {}, stale_owner=False),
    }
    assert covered(states[first])


async def test_the_start_pass_stores_each_uncovered_benchmark_in_its_own_commit(
    monkeypatch, caplog
):
    """Each benchmark or audience row's uncovered reader is re-checked and stored under
    its owner lock in its own commit; a failure fails the pass after the rest."""
    first, second, third, fourth = sorted(uuid4() for _ in range(4))
    good = ReaderState(_manifest(), 0, {"org/h": 1}, stale_owner=False)
    bad = replace(good, manifest=None)
    listed = {first: bad, second: good, third: bad, fourth: bad}
    rechecked = {first: bad, third: bad, fourth: good}
    log: dict[str, list] = {"locked": [], "commits": [], "stored": []}

    @asynccontextmanager
    async def begin():
        """One commit."""
        yield
        log["commits"].append(len(log["locked"]))

    @asynccontextmanager
    async def sessions():
        """One session listing three benchmarks and a fourth by its audience row."""
        yield SimpleNamespace(
            scalars=AsyncMock(side_effect=[[first, second, third], [fourth, first]]),
            begin=begin,
        )

    async def states(session, ids):
        """The listing's states first, then each re-check's."""
        found = rechecked if log["locked"] else listed
        return {benchmark: found[benchmark] for benchmark in ids}

    async def store(session, benchmark_id, families):
        """Record a whole store, or fail for the first benchmark."""
        assert families is None
        if benchmark_id == first:
            raise RuntimeError("boom")
        log["stored"].append(benchmark_id)
        return True

    async def lock(session, owners):
        """Record the owner lock."""
        log["locked"].extend(owners)

    asks = Mock()
    monkeypatch.setattr(benchmark_reader_totals, "reader_states", states)
    monkeypatch.setattr(benchmark_reader_totals, "store_reader_totals", store)
    monkeypatch.setattr(benchmark_reader_totals, "request_rebuilds", asks)
    monkeypatch.setattr(benchmark_reader_totals.leaderboard_totals, "lock_owners", lock)

    with (
        caplog.at_level(logging.WARNING, logger="ge_api.services.leaderboard_totals"),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await benchmark_reader_totals.backfill_reader_totals(sessions)

    assert log == {
        "locked": [first, third, fourth],
        "commits": [2, 3],
        "stored": [third],
    }
    asks.assert_called_once()
    assert asks.call_args.args[1] == [("benchmark", third)]
    assert asks.call_args.kwargs == {"cause": "reader_backfill"}
    assert (
        f"leaderboard totals reader_backfill failed kind=benchmark owner={first} "
        f"creator={ORDINARY_AUDIENCE} type=RuntimeError error=boom"
    ) in caplog.messages


def test_the_migration_counts_owner_writes_and_drops_on_downgrade(monkeypatch):
    """Upgrading creates the audience table as the model has it, with no FK, and the
    triggers raising an owner's generation on each write path; downgrade drops them."""
    migration = _migration(AUDIENCE_MIGRATION)
    create, drop, execute = Mock(), Mock(), Mock()
    monkeypatch.setattr(migration.op, "create_table", create)
    monkeypatch.setattr(migration.op, "drop_table", drop)
    monkeypatch.setattr(migration.op, "execute", execute)
    monkeypatch.setattr(migration.op, "f", lambda name: name)

    migration.upgrade()

    name, *items = create.call_args.args
    table = sa.Table(name, sa.MetaData(), *items)
    model = LeaderboardTotalsAudience.__table__
    assert name == model.name
    # STA-878c's revision adds the dependency columns; its own test holds them.
    later = {"group_ids", "held_families"}
    assert {c.name: (str(c.type), c.nullable) for c in table.c} == {
        c.name: (str(c.type), c.nullable) for c in model.c if c.name not in later
    }
    assert [c.name for c in table.primary_key] == ["benchmark_id", "audience"]
    assert not table.foreign_keys
    sql = " ".join(" ".join(call.args[0].split()) for call in execute.call_args_list)
    for event, tables in (
        ("INSERT", "REFERENCING NEW TABLE AS new_rows"),
        ("DELETE", "REFERENCING OLD TABLE AS old_rows"),
        ("UPDATE", "REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows"),
    ):
        trigger = f"trg_leaderboard_task_totals_owner_{event.lower()}"
        assert (
            f"CREATE OR REPLACE TRIGGER {trigger}"
            f" AFTER {event} ON leaderboard_task_totals {tables} FOR EACH STATEMENT"
            " EXECUTE FUNCTION raise_benchmark_owner_generation();"
        ) in sql
    assert (
        "CREATE OR REPLACE TRIGGER trg_leaderboard_task_totals_owner_truncate"
        " AFTER TRUNCATE ON leaderboard_task_totals FOR EACH STATEMENT"
        " EXECUTE FUNCTION drop_truncated_totals_audiences();"
    ) in sql
    assert "WHERE owner_kind = 'benchmark' AND creator = ''" in sql
    assert "DO UPDATE SET generation = a.generation + 1" in sql

    execute.reset_mock()
    migration.downgrade()

    dropped = " ".join(call.args[0] for call in execute.call_args_list)
    for event in ("insert", "delete", "update", "truncate"):
        assert f"DROP TRIGGER IF EXISTS trg_leaderboard_task_totals_owner_{event}" in (
            dropped
        )
    assert "DROP FUNCTION IF EXISTS raise_benchmark_owner_generation()" in dropped
    assert "DROP FUNCTION IF EXISTS drop_truncated_totals_audiences()" in dropped
    drop.assert_called_once_with(model.name)
