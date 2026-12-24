"""One member lock order for every writer (STA-413): the taxonomy trigger split, the
entry point's locks and their seal; `test_member_lock_writers.py` audits the writers."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from score_drain_support import SyncSession
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import SETTLED_KEY
from ge_api.services import canonical_task_counts, lock_order

_VERSIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


def _upgrade() -> tuple[dict[str, Any], list[str]]:
    """Run the STA-413 migration's upgrade against a mocked `op`."""
    migration = run_path(str(_VERSIONS / "20261205_member_lock_order.py"))
    operations = Mock()
    migration["upgrade"].__globals__["op"] = operations
    migration["upgrade"]()
    return migration, [call.args[0] for call in operations.execute.call_args_list]


def _created(statements: list[str]) -> dict[str, str]:
    """Each taxonomy trigger *statements* create, with the function it runs."""
    found = re.findall(
        r"CREATE TRIGGER (\w+) .*?ON task_taxonomy_assignments .*?FUNCTION (\w+)\(",
        "\n".join(statements),
        re.S,
    )
    return dict(found)


def test_taxonomy_triggers_lock_tasks_first_and_refresh_custom_rows_last() -> None:
    """Each taxonomy event's `a_` trigger locks task rows only, and the custom refresh
    moves to a `z_` trigger, which fires after the canonical one, without its lock."""
    # Review (2026-12-05, #3585): no two-transaction Postgres test here, since no test
    # uses a database (Tests rule 5, STA-107). The race was checked by hand, two psql
    # sessions on a local ge_test_* database, before and after (STA-413 logbook, 8).
    migration, statements = _upgrade()
    canonical = run_path(
        str(_VERSIONS / "20261204_canonical_member_statement_triggers.py")
    )
    source = run_path(str(_VERSIONS / "20261204_custom_benchmark_task_members.py"))
    assert (
        migration["PREVIOUS_TAXONOMY_REFRESH"].strip()
        in (source["_STATEMENT_FUNCTIONS"])
    )
    assert statements[0] == migration["TAXONOMY_REFRESH"]
    assert "lock_tasks => true" not in statements[0]
    created = _created(statements)
    for event, suffix in (("insert", "new"), ("update", "changed"), ("delete", "old")):
        lock = f"a_custom_benchmark_member_statement_taxonomy_{event}"
        refresh = f"z_custom_benchmark_member_statement_taxonomy_{event}"
        assert created[lock] == f"lock_custom_benchmark_member_taxonomy_tasks_{suffix}"
        assert created[refresh] == f"refresh_custom_benchmark_members_taxonomy_{suffix}"
        # Postgres fires one event's statement triggers in name order.
        middle = f"canonical_member_statement_taxonomy_{event}"
        assert f"CREATE TRIGGER {middle} " in canonical["_UP_TRIGGERS"]
        assert sorted([refresh, middle, lock]) == [lock, middle, refresh]
    assert "ORDER BY task_id FOR NO KEY UPDATE" in "\n".join(statements)


def test_taxonomy_trigger_split_downgrades_to_the_frozen_functions() -> None:
    """The downgrade restores the frozen refresh functions on the `a_` triggers and
    drops the `z_` triggers and the lock functions."""
    migration = run_path(str(_VERSIONS / "20261205_member_lock_order.py"))
    operations = Mock()
    migration["downgrade"].__globals__["op"] = operations
    migration["downgrade"]()
    statements = [call.args[0] for call in operations.execute.call_args_list]
    assert statements[0] == migration["PREVIOUS_TAXONOMY_REFRESH"].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
    )
    created = _created(statements)
    assert created == {
        f"a_custom_benchmark_member_statement_taxonomy_{event}": (
            f"refresh_custom_benchmark_members_taxonomy_{suffix}"
        )
        for event, suffix in (
            ("insert", "new"),
            ("update", "changed"),
            ("delete", "old"),
        )
    }
    assert all("DROP FUNCTION lock_custom" in s for s in statements[1:])


def _result(items: list[object]) -> MagicMock:
    """A mock Result whose `.all()` and iteration yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.__iter__.return_value = iter(items)
    return result


def _session(
    seen: list[str] | None = None, answers: Mapping[str, Sequence[object]] = {}
) -> SimpleNamespace:
    """A session in one open transaction that records each statement it runs, answering
    one that reads from an *answers* table with its rows."""

    async def run(statement: Any) -> MagicMock:
        """Record *statement* compiled for Postgres and return its answer or no rows."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if seen is not None:
            seen.append(sql)
        found = [rows for table, rows in answers.items() if f"FROM {table}" in sql]
        return _result(list(found[0]) if found else [])

    sync = SyncSession()
    return SimpleNamespace(sync_session=sync, info=sync.info, execute=run)


def _families(monkeypatch: pytest.MonkeyPatch, *families: tuple[str, str]) -> None:
    """Make every family read return *families*, as if each held member rows."""
    monkeypatch.setattr(
        canonical_task_counts, "_expand_families", AsyncMock(return_value=set(families))
    )
    monkeypatch.setattr(
        canonical_task_counts, "_member_families", AsyncMock(return_value=[*families])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [list, iter], ids=["list", "one-shot result"])
async def test_task_writes_lock_task_rows_then_member_rows_and_keys(
    monkeypatch: pytest.MonkeyPatch, given: Callable[[list[UUID]], Iterable[UUID]]
) -> None:
    """Written task rows lock first in id order, then canonical rows, the keys of custom
    members and of the written tasks, then custom rows, reading *tasks* only once."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    low, high = UUID(int=1), UUID(int=2)
    await canonical_task_counts.lock_task_writes(
        _session(seen), tasks=given([high, low])
    )
    tasks, forks, queued, canonical, keys, custom = seen
    assert tasks.startswith("SELECT tasks.task_id \nFROM tasks")
    assert tasks.index(str(low)) < tasks.index(str(high))
    assert tasks.endswith("ORDER BY tasks.task_id FOR NO KEY UPDATE")
    assert "FROM task_run_returns" in forks and "FOR " not in forks
    assert "FROM score_refresh_queue" in queued and "FOR " not in queued
    assert "FROM canonical_dataset_task_members" in canonical
    assert canonical.endswith("FOR UPDATE")
    assert keys.startswith("SELECT task_keys.task_id")
    assert "FROM custom_benchmark_task_members" in keys
    assert str(low) in keys and str(high) in keys
    assert custom.startswith("SELECT custom_benchmark_task_members.benchmark_id")


@pytest.mark.asyncio
async def test_a_task_row_lock_after_member_rows_began_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task row asked for once member rows are held raises, as any earlier stage does,
    before a statement runs."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    session = _session(seen)
    await canonical_task_counts.lock_canonical_members(session, families=[("o", "t")])
    ran = len(seen)
    with pytest.raises(lock_order.LockOrderError, match="'tasks'"):
        await canonical_task_counts.lock_task_writes(session, tasks=[uuid4()])
    assert len(seen) == ran


@pytest.mark.asyncio
async def test_a_member_lock_outside_the_held_set_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a transaction holds its member rows, asking for those again passes and a
    family outside them raises, before it locks a row."""
    session = _session()
    _families(monkeypatch, ("o", "a"))
    await canonical_task_counts.lock_task_writes(session, families=[("o", "a")])
    await canonical_task_counts.lock_canonical_members(session, families=[("o", "a")])
    _families(monkeypatch, ("o", "b"))
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "_lock_member_rows", lock)
    with pytest.raises(lock_order.LockOrderError, match="canonical_members:o/b"):
        await canonical_task_counts.lock_canonical_members(
            session, families=[("o", "b")]
        )
    lock.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_written_task_locks_the_keys_of_forks_returned_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task row's statement trigger rewrites the keys of forks returned to it, so the
    entry point locks those keys with the task's own."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    task, fork = UUID(int=1), UUID(int=2)
    session = _session(seen, {"task_run_returns": [(fork,)]})
    await canonical_task_counts.lock_task_writes(session, tasks=[task])
    (keys,) = [sql for sql in seen if sql.startswith("SELECT task_keys.task_id")]
    assert str(task) in keys and str(fork) in keys


@pytest.mark.parametrize("source", ["queued row", "settled ask"])
@pytest.mark.asyncio
async def test_the_entry_point_holds_the_families_its_commit_drain_adds(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """The entry point locks the families of runs queued on the written ones or settled
    here, so a later write of this transaction may queue any of them and still drain."""
    job, written, other = uuid4(), ("o", "a"), ("o", "b")

    async def expand(session: Any, **named: Any) -> set[tuple[str, str]]:
        """The named families and the written one, and the run's other family once its
        job is named."""
        ran = job in set(named.get("run_job_ids", ()))
        return {*named.get("families", ()), written, *([other] if ran else [])}

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    monkeypatch.setattr(
        canonical_task_counts,
        "_member_families",
        AsyncMock(side_effect=lambda session, expanded: sorted(expanded)),
    )
    queue = {"score_refresh_queue": [(job,)]} if source == "queued row" else {}
    session = _session(answers=queue)
    if source == "settled ask":
        session.info[SETTLED_KEY] = {job}
    held = await canonical_task_counts.lock_task_writes(session, families=[written])
    assert held == [written, other]
    # As `_drain` asks at commit, here for a row a later write queued on the other one.
    drained = await canonical_task_counts.lock_canonical_members(
        session, families=[other], follow_runs=False
    )
    assert other in drained


def _members_of_expanded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every expanded family hold member rows."""
    monkeypatch.setattr(
        canonical_task_counts,
        "_member_families",
        AsyncMock(side_effect=lambda session, expanded: sorted(expanded)),
    )


@pytest.mark.asyncio
async def test_the_entry_point_follows_a_queue_chain_across_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """J1, queued on a, runs on a and b; J2, queued on b, runs on b and c. The scan
    finds J2 only after J1 adds b, so a write to a holds c too."""
    a, b, c = ("o", "a"), ("o", "b"), ("o", "c")
    j1, j2 = UUID(int=1), UUID(int=2)
    runs = {j1: {a, b}, j2: {b, c}}

    async def expand(
        session: Any, *, families: Any = (), run_job_ids: Any = (), **_: Any
    ) -> set[tuple[str, str]]:
        """The named families and every family a named job's run touches."""
        return {*families, *(f for job in run_job_ids for f in runs[job])}

    async def run(statement: Any) -> MagicMock:
        """Answer a queue scan with the jobs queued on the families it names."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if "FROM score_refresh_queue" not in sql:
            return _result([])
        queued = ((j1, "a"), (j2, "b"))
        return _result([(job,) for job, on in queued if f"'{on}'" in sql])

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    session = _session()
    session.execute = run
    held = await canonical_task_counts.lock_task_writes(session, families=[a])
    assert held == [a, b, c]


@pytest.mark.asyncio
async def test_a_score_commit_locks_its_own_task_and_no_other_of_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job queued on a ran beside b: the commit's drain and its skip lock a alone, and
    b, which it never held, still raises when asked for later."""
    job, own, other = uuid4(), ("o", "a"), ("o", "b")

    async def expand(session: Any, **named: Any) -> set[tuple[str, str]]:
        """The named families, and the run's other one once its job is named."""
        ran = job in set(named.get("run_job_ids", ()))
        return {*named.get("families", ()), *([other] if ran else [])}

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    lock = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "_lock_member_rows", lock)
    session = _session(answers={"score_refresh_queue": [(job,)]})
    session.info[SETTLED_KEY] = {job}
    for _stage in ("drain", "skip"):
        held = await canonical_task_counts.lock_canonical_members(
            session, families=[own], follow_runs=False
        )
        assert held == [own]
    assert not lock_order.held(session, "rows", ["canonical_members:o/b"])
    await lock_order.lock_families(session, [own])
    with pytest.raises(lock_order.LockOrderError, match="canonical_members:o/b"):
        await canonical_task_counts.lock_canonical_members(session, families=[other])


@pytest.mark.asyncio
async def test_a_task_write_after_a_score_commits_lock_follows_no_new_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path that drains, then locks its own task again, asks for no other task of the
    run: the drain's lock closed the plan, so a queued job waits for a later drain."""
    job, own, other = uuid4(), ("o", "a"), ("o", "b")

    async def expand(session: Any, **named: Any) -> set[tuple[str, str]]:
        """The named families, and the run's other one once its job is named."""
        ran = job in set(named.get("run_job_ids", ()))
        return {*named.get("families", ()), *([other] if ran else [])}

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    session = _session(answers={"score_refresh_queue": [(job,)]})
    await canonical_task_counts.lock_canonical_members(
        session, families=[own], follow_runs=False
    )
    await lock_order.lock_families(session, [own])
    assert await canonical_task_counts.lock_task_writes(session, families=[own]) == [
        own
    ]
    assert lock_order.unplanned_jobs(session, {job}) == {job}


@pytest.mark.asyncio
async def test_the_entry_point_stops_once_a_pass_adds_no_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Score traffic queues a new job on a at every scan, each running only on a; the
    first pass adds no family, so the scan ends there instead of following arrivals."""
    a = ("o", "a")
    scans: list[UUID] = []

    async def expand(
        session: Any, *, families: Any = (), **_: Any
    ) -> list[tuple[str, str]]:
        """The named families: every job here runs on a alone."""
        return sorted(set(families))

    async def run(statement: Any) -> MagicMock:
        """Answer each queue scan with a job no earlier scan returned."""
        if "FROM score_refresh_queue" not in str(statement):
            return _result([])
        assert len(scans) < 3, "the closure followed new arrivals"
        scans.append(UUID(int=len(scans) + 1))
        return _result([(scans[-1],)])

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    session = _session()
    session.execute = run
    assert await canonical_task_counts.lock_task_writes(session, families=[a]) == [a]
    assert len(scans) == 1


@pytest.mark.asyncio
async def test_the_entry_point_holds_the_hop_of_a_family_the_drain_seeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """f returns to p, g to p and h to g. A refresh of p queues the custom-only g, and
    the drain expands g one hop to h, so a write to f holds h too."""
    f, g, h, p = ("o", "f"), ("o", "g"), ("o", "h"), ("o", "p")
    returns = {f: p, g: p, h: g}

    async def expand(
        session: Any, *, families: Any = (), **_: Any
    ) -> list[tuple[str, str]]:
        """One hop over the returns from the named families, as `_expand_families`."""
        seed = set(families)
        parents = {returns[family] for family in seed if family in returns}
        return sorted(seed | parents | {x for x, to in returns.items() if to in seed})

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    session = _session()
    await canonical_task_counts.lock_task_writes(session, families=[f])
    # As `_drain` asks at commit for the family `_defer_custom_only` queued.
    held = await canonical_task_counts.lock_canonical_members(session, families=[g])
    assert held == [f, g, h, p]


def test_member_records_take_one_pass_over_the_held_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recording n families reads the held records a few times per stage, not once per
    family, as a call per key would."""
    reads = 0
    outermost = lock_order._outermost

    def counted(transaction: Any) -> Any:
        """Count one read of a held record's transaction."""
        nonlocal reads
        reads += 1
        return outermost(transaction)

    monkeypatch.setattr(lock_order, "_outermost", counted)
    session = _session()
    families = [("o", f"t{i}") for i in range(200)]
    canonical_task_counts._reach_members(session, families, [])
    canonical_task_counts._reach_members(session, families, [])
    assert reads <= 2 * 3 * 3 * len(families)


@pytest.mark.asyncio
async def test_benchmark_writes_lock_its_families_and_the_added_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A membership write locks the families its benchmark's members and runs touch,
    with the tasks it adds, through the one entry point."""
    benchmark_id, added = uuid4(), uuid4()
    session = SimpleNamespace(execute=AsyncMock(return_value=_result([("o", "t")])))
    writes = AsyncMock(return_value=[("o", "t")])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    await canonical_task_counts.lock_benchmark_writes(session, benchmark_id, [added])
    (statement,) = session.execute.await_args.args
    assert str(statement) == str(
        canonical_task_counts._benchmark_families_select(benchmark_id)
    )
    writes.assert_awaited_once_with(
        session,
        referenced=[added],
        keys=[added],
        families=[("o", "t")],
        task_ids=[added],
    )


@pytest.mark.asyncio
async def test_a_publication_locks_its_orgs_before_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ingest batch locks an org, then its member rows; a publication of the same org
    must too, or each holds the lock the other waits for."""
    from ge_api.services import bundles
    from ge_core.ports.identity import Principal, Role

    taken: list[str] = []

    async def refusals(*_: object) -> list[None]:
        """Record the org locks `org_refusals` takes; refuse nothing."""
        taken.append("orgs")
        return [None]

    async def members(*_: object, **__: object) -> None:
        """Record the member locks, then stop before the bundle's writes."""
        taken.append("members")
        raise LookupError("stop")

    found = MagicMock(**{"tuples.return_value": []})
    session = AsyncMock(execute=AsyncMock(return_value=found))
    session.scalars = AsyncMock(return_value=[])
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", refusals)
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", members)
    item = SimpleNamespace(
        digest="sha256:" + "b" * 64,
        metadata=SimpleNamespace(org="o", name="new", qualified_name="o/new"),
    )
    with pytest.raises(LookupError):
        await bundles.index_prepared_bundles(
            session,
            Principal(user_id="u1", role=Role.CONTRIBUTOR),
            [item],
            member_families=[("o", "old")],
        )
    assert taken == ["orgs", "members"]


@pytest.mark.asyncio
async def test_a_publication_locks_the_versions_it_supersedes_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new version supersedes its identity's newest row, which a visibility change
    holds before member rows, so a publication locks that row as written first."""
    from ge_api.services import bundles
    from ge_core.ports.identity import Principal, Role

    newest, held = uuid4(), {}

    async def members(_session: object, **named: object) -> None:
        """Record the entry point's selectors, then stop before the bundle's writes."""
        held.update(named)
        raise LookupError("stop")

    async def scalars(statement: Any) -> list[UUID]:
        """The identity's versions answer with its newest row, and other reads none."""
        return [newest] if str(statement) == versions else []

    versions = str(bundles.identity_versions([("o", "t")]))
    found = MagicMock(**{"tuples.return_value": []})
    session = AsyncMock(execute=AsyncMock(return_value=found), scalars=scalars)
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[None]))
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", members)
    item = SimpleNamespace(
        digest="sha256:" + "c" * 64,
        metadata=SimpleNamespace(org="o", name="t", qualified_name="o/t"),
    )
    with pytest.raises(LookupError):
        await bundles.index_prepared_bundles(
            session,
            Principal(user_id="u1", role=Role.CONTRIBUTOR),
            [item],
            member_families=[("o", "t")],
        )
    assert held["tasks"] == [newest]


@pytest.mark.asyncio
async def test_revalidating_a_fork_holds_its_parents_other_returned_forks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forks a and b both return to p: removing a's return queues p, whose commit drain
    asks for b's members too, so revalidating a must hold b with them."""
    from ge_api.services import fork_run_returns

    a, b, p = ("o", "a"), ("o", "b"), ("o", "p")
    returns, fork_a = {a: p, b: p}, UUID(int=1)

    async def expand(
        session: Any, *, families: Any = (), task_ids: Any = (), **_: Any
    ) -> list[tuple[str, str]]:
        """One hop over the returns from the named families, as `_expand_families`."""
        seed = {*families, *([a] if fork_a in set(task_ids) else [])}
        parents = {returns[family] for family in seed if family in returns}
        return sorted(seed | parents | {f for f, to in returns.items() if to in seed})

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    monkeypatch.setattr(
        canonical_task_counts,
        "_member_families",
        AsyncMock(side_effect=lambda session, expanded: sorted(expanded)),
    )
    row = SimpleNamespace(fork_task_id=fork_a, parent_org="o", parent_name="p")
    session = _session(answers={"task_run_returns": [row], "tasks": [a]})
    session.add, session.scalars = Mock(), AsyncMock(return_value=[fork_a])
    await fork_run_returns.revalidate_returns(session, [fork_a])
    # As the commit's `_drain` asks for the families the removal queued.
    await canonical_task_counts.lock_canonical_members(session, families=[a, p])


@pytest.mark.asyncio
async def test_rows_a_foreign_key_references_lock_with_the_written_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A foreign key's check takes its task row `FOR KEY SHARE`, so a referenced row
    locks in that mode, in id order with written ones, and adds no key of its own."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    low, high = UUID(int=1), UUID(int=2)
    await canonical_task_counts.lock_task_writes(
        _session(seen), tasks=[high], referenced=[low]
    )
    shared, written, forks, *_, keys, _custom = seen
    assert str(low) in shared and shared.endswith("FOR KEY SHARE")
    assert str(high) in written and written.endswith("FOR NO KEY UPDATE")
    assert str(low) not in forks and str(low) not in keys and str(high) in keys


@pytest.mark.asyncio
async def test_a_referenced_row_locked_later_as_written_is_locked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row first only referenced is held `FOR KEY SHARE`, too weak for a write, so a
    later write of it locks it again; a row held as written is not re-locked shared."""
    _families(monkeypatch)
    seen: list[str] = []
    session, row = _session(seen), uuid4()
    await canonical_task_counts.lock_task_writes(session, referenced=[row])
    await canonical_task_counts.lock_task_writes(session, tasks=[row])
    await canonical_task_counts.lock_task_writes(session, referenced=[row])
    shared, written = [sql for sql in seen if "FROM tasks" in sql and "FOR " in sql]
    assert shared.endswith("FOR KEY SHARE") and written.endswith("FOR NO KEY UPDATE")


@pytest.mark.asyncio
async def test_a_fork_return_locks_the_fork_and_parent_rows_its_insert_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The return's foreign keys check the fork and parent rows, which a deletion or a
    visibility change holds before member rows, so the return locks them first too."""
    from ge_api.services import fork_run_returns
    from ge_core.ports.identity import Principal, Role

    fork = SimpleNamespace(task_id=uuid4(), org="u", name="f", digest="d")
    parent = SimpleNamespace(task_id=uuid4(), org="o", name="p", version=1)
    writes = AsyncMock(side_effect=LookupError("stop"))
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    monkeypatch.setattr(
        fork_run_returns, "_library_parent", AsyncMock(return_value=parent)
    )
    session = SimpleNamespace(get=AsyncMock(return_value=fork))
    with pytest.raises(LookupError):
        await fork_run_returns.return_runs(
            session, Principal(user_id="u1", role=Role.ADMIN), Mock(), fork.task_id
        )
    (call,) = writes.await_args_list
    assert call.kwargs["referenced"] == [fork.task_id, parent.task_id]


_MODE = re.compile(r"FOR (NO KEY UPDATE|UPDATE|KEY SHARE)$")


def _mode(sql: str) -> str:
    """The row-lock mode a statement ends with."""
    found = _MODE.search(sql)
    assert found is not None
    return found[1]


@pytest.mark.asyncio
async def test_version_locks_take_member_rows_after_the_task_and_group_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal locks its rows, the predecessors it rewires and the successor it points
    them at in one id-ordered pass, then run groups, then the member entry point."""
    from ge_api.services import task_deletion

    seen: list[str] = []
    previous, removed, successor = UUID(int=2), UUID(int=5), UUID(int=9)

    async def writes(_session: object, **named: object) -> list[object]:
        """Record the entry point's place among the statements and its selectors."""
        seen.append(f"lock_task_writes {named}")
        return []

    async def run(statement: Any) -> MagicMock:
        """Answer the predecessor and successor reads; record every statement."""
        sql = str(
            statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        seen.append(sql)
        if "WHERE tasks.superseded_by_task_id IN" in sql:
            return _result([(previous,)])
        if sql.startswith("SELECT tasks.superseded_by_task_id"):
            return _result([(successor,)])
        if sql.startswith("SELECT DISTINCT tasks.org"):
            return _result([("o", "beside")])
        return _result([])

    monkeypatch.setattr(task_deletion, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", writes)
    session = _session()
    session.execute = run
    await task_deletion.lock_versions(session, [("o", "t", removed)])
    locks = [sql for sql in seen if _MODE.search(sql)]
    tables = [sql.split("FROM ")[1].split()[0] for sql in locks]
    assert tables == ["custom_benchmarks", "tasks", "tasks", "tasks", "run_groups"]
    rows = [(UUID(re.findall(r"'([0-9a-f-]{36})'", sql)[0]), sql) for sql in locks[1:4]]
    assert [(row, _mode(sql)) for row, sql in rows] == [
        (previous, "NO KEY UPDATE"),
        (removed, "UPDATE"),
        (successor, "KEY SHARE"),
    ]
    # The recount of the runs an unapproved version hid writes those rows too.
    held = dict(tasks=[removed, previous], families=[("o", "t"), ("o", "beside")])
    assert seen[-1] == f"lock_task_writes {held}"


@pytest.mark.asyncio
async def test_version_locks_take_review_families_alone_after_identities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal holds each removed family's review key alone after the identities and
    before any row, so a review writer of the family waits for it or holds it off."""
    from ge_api.services import task_deletion

    seen: list[str] = []

    async def identities(_session: object, pairs: Iterable[tuple[str, str]]) -> None:
        """Record the identity step's place and families."""
        seen.append(f"identities {sorted(set(pairs))}")

    monkeypatch.setattr(task_deletion, "lock_task_identities", identities)
    monkeypatch.setattr(
        canonical_task_counts, "lock_task_writes", AsyncMock(return_value=[])
    )
    session = cast(AsyncSession, _session(seen))
    versions = [
        ("o", "t", UUID(int=5)),
        ("o", "t", UUID(int=6)),
        ("a", "b", UUID(int=7)),
    ]
    await task_deletion.lock_versions(session, versions)
    assert [n for n, sql in enumerate(seen) if "human-review-family:" in sql] == [1]
    assert seen[0] == "identities [('a', 'b'), ('o', 't')]"
    assert "pg_advisory_xact_lock(hashtextextended(" in seen[1]
    assert "_shared" not in seen[1]
    assert re.findall(r"'(human-review-family:[^']*)'", seen[1]) == [
        'human-review-family:["a", "b"]',
        'human-review-family:["o", "t"]',
    ]
    assert "FROM custom_benchmarks" in seen[2] and _mode(seen[2]) == "UPDATE"


@pytest.mark.asyncio
async def test_overlapping_row_modes_take_strongest_in_global_order() -> None:
    """Every overlapping id is locked once, in its strongest requested mode."""
    seen: list[str] = []
    ids = {n: UUID(int=n) for n in range(1, 8)}
    await canonical_task_counts.lock_task_rows(
        _session(seen),
        referenced=[ids[n] for n in (7, 5, 3, 2, 1, 2)],
        tasks=[ids[n] for n in (6, 5, 4, 2)],
        deleted=[ids[n] for n in (6, 5, 3)],
    )
    assert all("ORDER BY tasks.task_id" in sql for sql in seen)
    groups = [
        [(UUID(raw), _mode(sql)) for raw in re.findall(r"'([0-9a-f-]{36})'", sql)]
        for sql in seen
    ]
    assert [row for group in groups for row in group] == [
        (ids[1], "KEY SHARE"),
        (ids[2], "NO KEY UPDATE"),
        (ids[3], "UPDATE"),
        (ids[4], "NO KEY UPDATE"),
        (ids[5], "UPDATE"),
        (ids[6], "UPDATE"),
        (ids[7], "KEY SHARE"),
    ]
    assert groups[4] == [(ids[5], "UPDATE"), (ids[6], "UPDATE")]


@pytest.mark.asyncio
async def test_a_row_held_for_removal_is_not_locked_again() -> None:
    """A row held `FOR UPDATE` covers a later write or reference of it; a row held as
    written is locked again `FOR UPDATE` when a removal asks for it."""
    seen: list[str] = []
    session, kept, gone = _session(seen), uuid4(), uuid4()
    await canonical_task_counts.lock_task_rows(session, deleted=[gone], tasks=[kept])
    await canonical_task_counts.lock_task_rows(session, tasks=[gone], referenced=[gone])
    await canonical_task_counts.lock_task_rows(session, deleted=[kept])
    modes = [(_mode(sql), str(kept) in sql) for sql in seen]
    assert sorted(modes[:2]) == [("NO KEY UPDATE", True), ("UPDATE", False)]
    assert modes[2:] == [("UPDATE", True)]


def test_a_stage_recorded_before_the_transaction_begins_binds_to_it() -> None:
    """A lock asked before any statement records under no transaction; the one its
    statement begins next takes the record, so an earlier stage still raises after."""
    from sqlalchemy.orm import Session

    session = Session()
    lock_order.reach_all(session, "members", ["custom_members:o/t"])
    session.begin()
    with pytest.raises(lock_order.LockOrderError):
        lock_order.reach_all(session, "tasks", ["task:x"])
    session.close()


@pytest.mark.asyncio
async def test_a_key_named_without_its_task_row_locks_in_the_key_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parent's revalidation names a returned fork's key and not its row: the key
    locks with the family's keys, and no task row locks for it."""
    _families(monkeypatch, ("o", "t"))
    seen: list[str] = []
    fork = uuid4()
    await canonical_task_counts.lock_task_writes(
        _session(seen), keys=[fork], families=[("o", "t")]
    )
    (keys,) = [sql for sql in seen if sql.startswith("SELECT task_keys.task_id")]
    assert str(fork) in keys
    assert not [sql for sql in seen if "FROM tasks" in sql and "FOR " in sql]


@pytest.mark.parametrize("phase", ["readiness", "dataset", "commit"])
async def test_publish_leaves_late_shared_run_for_next_drain(
    monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """Another writer queues a shared run after ingest sealed the publication."""
    from ge_api.services import score_projection

    fork = ("dev-admin", "attrs-fork")
    parent = ("agentdrift", "step-01172")
    early, late = uuid4(), uuid4()
    queue = [(early,)]
    session = _session(answers={"score_refresh_queue": queue})

    async def expand(session: Any, **named: Any) -> list[tuple[str, str]]:
        """Only the late run adds a parent to the dataset family."""
        return sorted(
            {
                fork,
                *named.get("families", ()),
                *([parent] if late in named.get("run_job_ids", ()) else []),
            }
        )

    monkeypatch.setattr(canonical_task_counts, "_expand_families", expand)
    _members_of_expanded(monkeypatch)
    await canonical_task_counts.lock_task_writes(session, families=[fork])
    session.scalars = AsyncMock(return_value=_result([]))
    queue.append((late,))
    if phase == "readiness":
        await canonical_task_counts.refresh_canonical_member_readiness(
            session, [uuid4()]
        )
    elif phase == "dataset":
        await canonical_task_counts.lock_canonical_members(
            session, dataset_ids=[uuid4()]
        )

    rows = [
        SimpleNamespace(
            queue_id=i,
            task_org=fork[0],
            task_name=fork[1],
            job_id=job,
            in_commit=i == 0,
            drain_only=False,
            queued_by_insert=True,
        )
        for i, job in enumerate([None, early, late])
    ]
    session.flush = AsyncMock()
    read = session.execute
    session.execute = AsyncMock(return_value=_result(rows))
    drain, request = AsyncMock(), Mock()
    monkeypatch.setattr(score_projection, "drain", drain)
    monkeypatch.setattr(score_projection, "request_score_drain", request)
    monkeypatch.setattr(score_projection, "can_drain", lambda: True)
    await score_projection.project_pending(session)
    drain.assert_awaited_once_with(session, rows[:2])
    request.assert_called_once_with(session)

    # Its other task must still pass the seal. The next transaction can take it.
    session.execute = read
    with pytest.raises(lock_order.LockOrderError, match="agentdrift/step-01172"):
        await canonical_task_counts.lock_canonical_members(session, families=[parent])
    session.sync_session.root = SyncSession().root
    held = await canonical_task_counts.lock_canonical_members(session, families=[fork])
    assert held == sorted([fork, parent])


async def test_publish_plans_jobs_its_membership_trigger_will_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue is empty until membership insertion queues a descendant's trial."""
    from ge_api.services import harbor_dataset_publish as publish
    from ge_api.services import publication_ranking

    job = uuid4()
    fork = ("dev-admin", "attrs-fork")
    other = ("dev-admin", "step-01172-fork")
    parent = ("agentdrift", "step-01172")
    digest = "sha256:" + "a" * 64
    item = SimpleNamespace(
        metadata=SimpleNamespace(org="o", name="attrs"), digest=digest
    )
    monkeypatch.setattr(
        publication_ranking,
        "publication_families_for_name",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        publication_ranking, "returned_fork_families", AsyncMock(return_value=set())
    )
    session = _session()

    async def read(stmt: Any) -> MagicMock:
        """Answer the future trigger's recursive read and the shared run expansion."""
        sql = str(
            stmt.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        if "WITH RECURSIVE" in sql:
            assert digest in sql and "forked_from_digest" in sql and "trials" in sql
            # A deleted root may still have forks. Seed from the incoming bytes.
            assert "unnest(" in sql.split("UNION")[0]
            return _result([(*fork, job)])
        if "run_group_attempt_executions" in sql and str(job) in sql:
            return _result([other])
        if (
            "task_run_returns.parent_org" in sql
            and other[1] in sql
            and "SELECT DISTINCT task_run_returns.parent_org" in sql
        ):
            return _result([parent])
        return _result([])

    session.execute = read

    async def index(session: Any, *args: Any, **kwargs: Any) -> None:
        """Take the ingest locks, then ask for the run's tasks as a later drain may."""
        await canonical_task_counts.lock_task_writes(
            session, families=kwargs["member_families"]
        )
        await lock_order.lock_families(session, [fork])
        await canonical_task_counts.lock_canonical_members(
            session, families=[fork, other, parent]
        )
        raise LookupError("drained")

    monkeypatch.setattr(publish, "index_prepared_bundles", index)
    with pytest.raises(LookupError, match="drained"):
        await publish.PostgresDatasetPublisher._publish_locked(
            SimpleNamespace(_principal=None),
            session,
            SimpleNamespace(
                manifest=SimpleNamespace(dataset=SimpleNamespace(name="o/d"))
            ),
            SimpleNamespace(tasks=[item]),
            None,
        )
