"""Unit tests of the custom benchmark service's member writes, on a fake session."""

from __future__ import annotations

from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmarks_unit_support import (
    ADMIN,
    EARLIER,
    LATER,
    OWNER,
    Result,
    Session,
    benchmark,
    task,
)
from custom_benchmarks_unit_support import member_locks as member_locks
from custom_benchmarks_unit_support import notices as notices
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import elements, operators, selectable

import ge_api.services.custom_benchmarks as cb
from ge_api.db.base import uuid_array
from ge_api.db.tables import CustomBenchmark, CustomBenchmarkTask, Task
from ge_api.db.tables.tasks import (
    GENERATED_ORIGIN_APPROVED,
    GENERATED_ORIGIN_UNAPPROVED,
)
from ge_api.services import (
    analyze_stats,
    benchmark_sharing,
    campaign_cells,
    comparison_verdicts,
    fork_updates,
    lock_order,
    score_projection,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    MembersChanged,
)

pytestmark = pytest.mark.usefixtures("member_locks")
PROJECTED = uuid4()
QUEUED = ("acme", "queued")


def member(held: CustomBenchmark, ordinal: int, version: Task) -> CustomBenchmarkTask:
    """The member row placing *version* at *ordinal* in *held*."""
    return CustomBenchmarkTask(
        benchmark_id=held.benchmark_id,
        ordinal=ordinal,
        task_id=version.task_id,
        task_digest=version.digest,
    )


def family(version: Task) -> SimpleNamespace:
    """The row a member-family read returns for *version*."""
    return SimpleNamespace(task_id=version.task_id, org=version.org, name=version.name)


def placed(session: Session) -> list[tuple[int, UUID, str]]:
    """The ordinal, task and digest of each member row the write added."""
    return [
        (row.ordinal, row.task_id, row.task_digest)
        for row in session.added
        if isinstance(row, CustomBenchmarkTask)
    ]


def kept_orders(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> set[tuple[UUID, ...]]:
    """Record the `ids` each statement binds: the members a rewrite keeps, in order."""
    kept: set[tuple[UUID, ...]] = set()
    for name in ("scalars", "execute"):
        read = getattr(session, name)

        async def recorded(statement: Any, *args: Any, read: Any = read) -> Any:
            """Keep the statement's `ids`, then answer as the session would."""
            ids = statement.compile(dialect=postgresql.dialect()).params.get("ids")
            if ids is not None:
                kept.add(tuple(ids))
            return await read(statement, *args)

        monkeypatch.setattr(session, name, recorded)
    return kept


@pytest.fixture
def follows(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Recorders for what a member write marks and follows; the score queue holds one
    projected job and one queued family, and `asked` keeps each family read's ids."""
    seen = SimpleNamespace(
        marked=[],
        batch_marked=[],
        asked=[],
        follow_queued_jobs=AsyncMock(return_value=True),
        follow_added_members=AsyncMock(),
        follow_new_versions=AsyncMock(),
        follow_comparisons=AsyncMock(),
        lock_owners=AsyncMock(),
    )

    async def project(
        *_args: object, **_kwargs: object
    ) -> tuple[set[UUID], set[tuple[str, str]]]:
        """A fresh projection each call, since the caller grows its family set."""
        return {PROJECTED}, {QUEUED}

    async def mark(
        _session: object, held: CustomBenchmark, members: dict[UUID, tuple[str, str]]
    ) -> None:
        """Record the benchmark marked and the member families it was given."""
        seen.marked.append((held, dict(members)))

    async def mark_batch(
        _session: object, _ids: object, members: dict[UUID, tuple[str, str]]
    ) -> None:
        """Record the member families a batch mark was given."""
        seen.batch_marked.append(dict(members))

    def asked(ids: Iterable[UUID]) -> Any:
        """Record the ids a family read asks for, then bind them as the real helper."""
        wanted = list(ids)
        seen.asked.append(set(wanted))
        return uuid_array(wanted)

    seen.project = AsyncMock(side_effect=project)
    monkeypatch.setattr(score_projection, "project_before_locks", seen.project)
    monkeypatch.setattr(analyze_stats, "mark_member_boards", mark)
    monkeypatch.setattr(analyze_stats, "mark_member_boards_batch", mark_batch)
    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", seen.follow_queued_jobs)
    monkeypatch.setattr(
        campaign_cells, "follow_added_members", seen.follow_added_members
    )
    monkeypatch.setattr(campaign_cells, "follow_new_versions", seen.follow_new_versions)
    monkeypatch.setattr(
        comparison_verdicts, "follow_comparisons", seen.follow_comparisons
    )
    monkeypatch.setattr(lock_order, "lock_owners", seen.lock_owners)
    monkeypatch.setattr(cb, "uuid_array", asked)
    return seen


@pytest.mark.parametrize(
    ("dropped", "moved", "notified"), [(1, 0, True), (0, 2, True), (0, 0, False)]
)
async def test_a_rewrite_notifies_readers_only_when_a_member_left_or_moved(
    notices: AsyncMock, dropped: int, moved: int, notified: bool
) -> None:
    """A rewrite returns the members it dropped, evicts this benchmark's loaded member
    rows, and sends readers a notice only when a member left or changed place."""
    held, kept, gone = benchmark(), task("kept"), task("gone")
    stale, elsewhere = member(held, 0, kept), member(benchmark(), 0, kept)
    session = Session(
        scalars=[[gone.task_id][:dropped]],
        executes=[Result(rowcount=moved)],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )
    session.identity_map = {"stale": stale, "elsewhere": elsewhere, "held": held}

    result = await cb._rewrite_members(session, held.benchmark_id, [kept.task_id])

    assert result == ({gone.task_id} if dropped else set())
    assert session.expunged == [stale]
    assert session.identity_map == {"elsewhere": elsewhere, "held": held}
    assert (
        notices.await_args_list
        == [call(session, held.benchmark_id, benchmark=held)] * notified
    )


@pytest.mark.parametrize("change", [None, "extra", "missing", "another"])
async def test_a_member_write_is_refused_unless_the_members_are_the_set_read(
    change: str | None,
) -> None:
    """The live members come back with their digests when they are the set the caller
    read, in any order; one more, one fewer or a different member is refused."""
    held, first, second, third = benchmark(), task("first"), task("second"), task("t")
    expected = {
        None: [second.task_id, first.task_id],
        "extra": [first.task_id, second.task_id, third.task_id],
        "missing": [first.task_id],
        "another": [first.task_id, third.task_id],
    }[change]
    session = Session(scalars=[[member(held, 0, first), member(held, 1, second)]])

    if change is None:
        assert await cb.require_members(session, held.benchmark_id, expected) == {
            first.task_id: first.digest,
            second.task_id: second.digest,
        }
    else:
        with pytest.raises(MembersChanged, match="reload before saving"):
            await cb.require_members(session, held.benchmark_id, expected)


# Review finding in part shown invalid: a database read of the new ordinals is barred
# (Tests 5), so the renumbering UPDATE's SQL runs unpinned. The ids each rewrite binds,
# which members stay and in what order, are the code's choice and pinned here.
# Also invalid: a reorder's only notice is `_rewrite_members`' own, pinned in its test.
@pytest.mark.parametrize(("kept", "moved"), [(("third", "first"), 2), ((), 0)])
async def test_a_new_order_drops_the_members_left_out_and_follows_their_families(
    monkeypatch: pytest.MonkeyPatch,
    follows: SimpleNamespace,
    notices: AsyncMock,
    kept: tuple[str, ...],
    moved: int,
) -> None:
    """Reordering drops the members left out (all, for an empty order) and marks boards
    with their families; the follow withdraws them and no campaign gains members."""
    held = benchmark(updated_at=EARLIER)
    tasks = {name: task(name) for name in ("first", "second", "third")}
    dropped = [version for name, version in tasks.items() if name not in kept]
    session = Session(
        scalar=[held],
        scalars=[
            [
                member(held, place, version)
                for place, version in enumerate(tasks.values())
            ],
            [version.task_id for version in dropped],
            [uuid4()],
        ],
        executes=[Result(rowcount=moved), [family(version) for version in dropped]],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )
    orders = kept_orders(monkeypatch, session)

    ordered = await cb.set_member_order(
        session,
        OWNER,
        held.benchmark_id,
        [tasks[name].task_id for name in kept],
        [version.task_id for version in tasks.values()],
    )

    families = {version.task_id: ("acme", version.name) for version in dropped}
    assert ordered.updated_at > EARLIER
    assert orders == {tuple(tasks[name].task_id for name in kept)}
    assert follows.asked == [set(families)]
    assert follows.marked == [(held, families)]
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.args[2] == []
    assert followed.kwargs == {
        "families": {QUEUED, *families.values()},
        "withdrawing": True,
        "adding": False,
    }


@pytest.mark.usefixtures("follows", "notices")
@pytest.mark.parametrize(
    ("order", "read", "error", "message"),
    [
        (["first", "first"], ["first"], CustomBenchmarkInvalid, "only once"),
        (["first", "stranger"], ["first"], CustomBenchmarkConflict, "not members"),
        (["first"], ["first", "second"], MembersChanged, "reload before saving"),
    ],
)
async def test_an_order_naming_a_task_twice_a_stranger_or_stale_members_is_refused(
    order: list[str], read: list[str], error: type[Exception], message: str
) -> None:
    """An order naming a task twice or a task that is not a member, or made from a
    member list that has since changed, is refused and the benchmark keeps its order."""
    held = benchmark(updated_at=EARLIER)
    tasks = {name: task(name) for name in ("first", "second", "stranger")}
    session = Session(scalar=[held], scalars=[[member(held, 0, tasks["first"])], []])

    with pytest.raises(error, match=message):
        await cb.set_member_order(
            session,
            OWNER,
            held.benchmark_id,
            [tasks[name].task_id for name in order],
            [tasks[name].task_id for name in read],
        )

    assert held.updated_at == EARLIER


async def test_closing_follows_the_carries_of_every_member_family(
    follows: SimpleNamespace,
) -> None:
    """Closing a benchmark locks its owner and withdraws the carries of every member's
    family along with the queued ones."""
    held, first, second = benchmark(), task("first"), task("second")
    session = Session(
        scalars=[[first.task_id, second.task_id]],
        executes=[[family(first), family(second)]],
    )

    await cb.follow_closed(session, held.benchmark_id)

    assert follows.asked == [{first.task_id, second.task_id}]
    follows.lock_owners.assert_awaited_once_with(session, [held.benchmark_id])
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.kwargs == {
        "families": {QUEUED, ("acme", "first"), ("acme", "second")},
        "withdrawing": True,
    }


@pytest.mark.parametrize(
    "columns", [{"contributor_id": "someone-else"}, {"forked_from_digest": None}]
)
async def test_only_the_owners_own_forks_are_appended(
    follows: SimpleNamespace, notices: AsyncMock, columns: dict[str, str | None]
) -> None:
    """A version another contributor made, or one that is not a fork, is refused by
    name and no member is added."""
    parent = task("ledger").digest
    fork = task("ledger", **({"forked_from_digest": parent} | columns))
    session = Session(executes=[[(0,)]], scalars=[[]])

    with pytest.raises(CustomBenchmarkConflict, match="acme/ledger is not a fork"):
        await cb.append_forks(session, benchmark(), [fork])

    assert (placed(session), follows.marked) == ([], [])


@pytest.mark.parametrize("count", [2, 0])
async def test_forks_go_after_the_last_member_and_only_a_real_append_marks(
    follows: SimpleNamespace, notices: AsyncMock, count: int
) -> None:
    """The owner's forks go after the last member in the order given and mark the
    boards; an empty list adds, notifies and marks nothing."""
    held = benchmark()
    parent = task("ledger").digest
    forks = [task(f"fork{i}", forked_from_digest=parent) for i in range(count)]
    # Three members, the last at ordinal 6: the next ordinal is not the member count.
    session = Session(executes=[[(7,)]], scalars=[[]])

    await cb.append_forks(session, held, forks)

    assert placed(session) == [
        (7 + offset, fork.task_id, fork.digest) for offset, fork in enumerate(forks)
    ]
    assert follows.marked == ([(held, {})] if count else [])
    assert notices.await_count == (1 if count else 0)


class _MemberCensus(Session):
    """The next ordinal, and the member count when the statement selects both."""

    def __init__(self, start: int, members: int) -> None:
        """Hold *start* and *members*; the queue stays empty."""
        super().__init__()
        self.start = start
        self.members = members

    async def execute(self, statement: object, *_args: object) -> Result:
        """One row. A second column is the live member count the old guard read."""
        columns = getattr(statement, "selected_columns", ())
        row = (self.start, self.members) if len(columns) > 1 else (self.start,)
        return Result([row])


async def test_an_append_past_the_old_member_bound_is_placed(
    notices: AsyncMock,
) -> None:
    """A benchmark already past the removed 100,000 members still appends, after
    the last ordinal rather than after that count."""
    versions = [task("t0"), task("t1")]
    start = 7
    session = _MemberCensus(start, 100_001)

    await cb._append_members(session, benchmark(), versions)

    assert placed(session) == [
        (start + offset, version.task_id, version.digest)
        for offset, version in enumerate(versions)
    ]
    assert notices.await_count == 1


def test_a_member_order_accepts_a_list_past_the_old_member_bound() -> None:
    """A full-list save accepts 100,001 ids in both lists, past the removed bound."""
    from uuid import UUID

    from ge_api.schemas import CustomBenchmarkOrder

    ids = [UUID(int=number) for number in range(100_001)]
    order = CustomBenchmarkOrder.model_validate(
        {"task_ids": ids, "expected_task_ids": ids}
    )
    assert [len(order.task_ids), len(order.expected_task_ids)] == [100_001, 100_001]


@pytest.mark.parametrize(
    ("visibility", "refused"),
    [("public", False), ("private", False), ("public", True)],
)
async def test_an_append_to_a_published_benchmark_needs_approved_members(
    monkeypatch: pytest.MonkeyPatch, notices: AsyncMock, visibility: str, refused: bool
) -> None:
    """Appending to a published benchmark first checks every added version is
    approved, and a refusal adds and notifies nothing; a private one checks nothing."""
    refusal = CustomBenchmarkInvalid("Generated tasks require security approval")
    approved = AsyncMock(side_effect=refusal if refused else None)
    monkeypatch.setattr(benchmark_sharing, "require_approved_members", approved)
    first, second = task("first"), task("second")
    session = Session(executes=[[(0,)]])

    if refused:
        with pytest.raises(CustomBenchmarkInvalid) as caught:
            await cb._append_members(
                session, benchmark(visibility=visibility), [first, second]
            )
        assert caught.value is refusal
    else:
        await cb._append_members(
            session, benchmark(visibility=visibility), [first, second]
        )

    assert [checked.kwargs["adding"] for checked in approved.await_args_list] == (
        [[first.task_id, second.task_id]] if visibility == "public" else []
    )
    assert placed(session) == (
        []
        if refused
        else [(0, first.task_id, first.digest), (1, second.task_id, second.digest)]
    )
    assert notices.await_count == (0 if refused else 1)


@pytest.mark.parametrize("joined", [True, False])
async def test_live_campaigns_get_the_added_members_again_only_if_the_follow_did_not(
    follows: SimpleNamespace, notices: AsyncMock, joined: bool
) -> None:
    """Live campaigns go to the score follow with the added members; if the follow did
    not add them, the campaigns are locked and given the members again."""
    pinned = sorted([uuid4(), uuid4()], reverse=True)
    follows.follow_queued_jobs.return_value = joined
    # The locking re-read returns the same campaigns in id order.
    session = Session(executes=[[(0,)]], scalars=[pinned, sorted(pinned)])

    await cb.append_forks(
        session, benchmark(), [task("fork", forked_from_digest=task("ledger").digest)]
    )

    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.args[2] == pinned
    assert (followed.kwargs["adding"], followed.kwargs["withdrawing"]) == (True, False)
    if joined:
        follows.follow_added_members.assert_not_awaited()
    else:
        follows.follow_added_members.assert_awaited_once_with(session, sorted(pinned))


async def test_a_save_moves_its_holders_and_their_campaigns_off_the_old_version(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """A save marks the moved benchmarks' boards with the old and new versions'
    families, and asks each live campaign to move its open tiles off the old one."""
    old, new = task("ledger"), task("ledger", version=2)
    campaign, moved = uuid4(), [benchmark(), benchmark()]
    session = Session(
        scalars=[moved, [campaign], [campaign]],
        executes=[Result(), Result(), [family(old), family(new)]],
    )

    await cb.repoint_members(session, OWNER, old, new)

    assert follows.asked == [{old.task_id, new.task_id}]
    assert follows.batch_marked == [
        {old.task_id: ("acme", "ledger"), new.task_id: ("acme", "ledger")}
    ]
    follows.follow_new_versions.assert_awaited_once_with(
        session, [(campaign, old.task_id)]
    )
    notices.assert_awaited_once_with(session, benchmarks=moved)


async def test_a_save_that_no_editable_benchmark_holds_moves_nothing(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """When no editable live benchmark holds the old version, a save moves no member,
    projects no score, marks no board and sends no notice."""
    old, new = task("ledger"), task("ledger", version=2)

    await cb.repoint_members(Session(scalars=[[], [], []]), OWNER, old, new)

    follows.project.assert_not_awaited()
    assert follows.batch_marked == []
    notices.assert_not_awaited()


async def test_an_append_adds_only_new_versions_after_the_members_and_marks_them(
    follows: SimpleNamespace, notices: AsyncMock, member_locks: SimpleNamespace
) -> None:
    """Appending the owner's versions skips ones already members, locks and places the
    rest after the last member, re-reads the benchmark under its lock and marks them."""
    held, kept, new = benchmark(), task("kept"), task("new")
    session = Session(
        scalar=[held, held],
        scalars=[[kept, new], [member(held, 3, kept)], []],
        executes=[[(4,)], [family(new)]],
    )

    appended = await cb.append_owned_tasks(
        session,
        OWNER,
        held.benchmark_id,
        [(kept.task_id, kept.digest), (new.task_id, new.digest)],
    )

    assert placed(session) == [(4, new.task_id, new.digest)]
    member_locks.benchmark.assert_awaited_once_with(
        session, held.benchmark_id, [new.task_id]
    )
    assert session.refreshed == [appended]
    assert follows.asked == [{new.task_id}]
    assert follows.marked == [(held, {new.task_id: ("acme", "new")})]


async def test_an_append_of_versions_already_members_adds_and_marks_nothing(
    follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Appending only versions the benchmark already holds adds no row, sends no
    notice and marks no board."""
    held, kept = benchmark(), task("kept")
    session = Session(
        scalar=[held, held],
        scalars=[[kept], [member(held, 0, kept)], []],
        executes=[[(1,)]],
    )

    await cb.append_owned_tasks(
        session, OWNER, held.benchmark_id, [(kept.task_id, kept.digest)]
    )

    assert (placed(session), follows.marked) == ([], [])
    notices.assert_not_awaited()


async def test_a_version_whose_task_is_a_member_at_another_digest_is_refused() -> None:
    """Appending a version whose task is already a member at another digest is
    refused, and nothing is added."""
    held, kept = benchmark(), task("kept", version=2)
    older = member(held, 0, task("kept", task_id=kept.task_id))
    session = Session(scalar=[held, held], scalars=[[kept], [older]], executes=[[(1,)]])

    with pytest.raises(CustomBenchmarkConflict, match="another digest"):
        await cb.append_owned_tasks(
            session, OWNER, held.benchmark_id, [(kept.task_id, kept.digest)]
        )

    assert placed(session) == []


@pytest.mark.usefixtures("follows", "notices")
@pytest.mark.parametrize("pick", ["twice", "another owner's", "another digest"])
async def test_an_append_of_versions_not_exactly_the_owners_is_refused(
    pick: str,
) -> None:
    """Naming a version twice, one the owner did not make, or one whose digest moved
    is refused before the benchmark is locked."""
    held, ledger = benchmark(), task("ledger")
    digest = task("ledger").digest if pick == "another digest" else ledger.digest
    references = [(ledger.task_id, digest)] * (2 if pick == "twice" else 1)
    session = Session(
        scalar=[held, held],
        scalars=[[] if pick == "another owner's" else [ledger], [], []],
        executes=[[(0,)], [family(ledger)]],
    )

    with pytest.raises(
        CustomBenchmarkInvalid,
        match="only once" if pick == "twice" else "exact task versions",
    ):
        await cb.append_owned_tasks(session, OWNER, held.benchmark_id, references)

    assert session.refreshed == []


@pytest.mark.parametrize("locked", [False, True])
@pytest.mark.parametrize(
    ("columns", "message"),
    [({"archived_at": LATER}, "is archived"), ({"visibility": "public"}, "published")],
)
@pytest.mark.usefixtures("follows", "notices")
async def test_an_append_checks_the_benchmark_before_and_again_under_its_lock(
    monkeypatch: pytest.MonkeyPatch, locked: bool, columns: dict[str, Any], message: str
) -> None:
    """An archived or published benchmark refuses its owner's append before the lock if
    the first read shows it, else under the lock; nothing is added."""
    monkeypatch.setattr(benchmark_sharing, "require_approved_members", AsyncMock())
    held, ledger = benchmark(), task("ledger")
    changed = benchmark(benchmark_id=held.benchmark_id, **columns)
    session = Session(
        scalar=[held, changed] if locked else [changed, changed],
        scalars=[[ledger], [], []],
        executes=[[(0,)], [family(ledger)]],
    )

    with pytest.raises(CustomBenchmarkConflict, match=message):
        await cb.append_owned_tasks(
            session, OWNER, held.benchmark_id, [(ledger.task_id, ledger.digest)]
        )

    assert placed(session) == []
    assert session.refreshed == ([changed] if locked else [])


async def test_a_replace_appends_the_new_versions_drops_the_rest_and_marks_both(
    monkeypatch: pytest.MonkeyPatch, follows: SimpleNamespace, notices: AsyncMock
) -> None:
    """Replacing appends the versions not yet members and keeps only the named ones in
    order, then marks boards with the families of both those added and those dropped."""
    held = benchmark()
    old, kept, new = task("old"), task("kept"), task("new")
    session = Session(
        scalar=[held, held],
        scalars=[
            [kept, new],
            [member(held, 2, old), member(held, 5, kept)],
            [old.task_id],
            [],
        ],
        executes=[[(6,)], Result(rowcount=1), [family(new), family(old)]],
        gets={(CustomBenchmark, held.benchmark_id): held},
    )
    orders = kept_orders(monkeypatch, session)

    await cb.replace_owned_tasks(
        session,
        OWNER,
        held.benchmark_id,
        [(kept.task_id, kept.digest), (new.task_id, new.digest)],
    )

    assert placed(session) == [(6, new.task_id, new.digest)]
    assert orders == {(kept.task_id, new.task_id)}
    assert follows.asked == [{new.task_id, old.task_id}]
    assert follows.marked == [
        (held, {new.task_id: ("acme", "new"), old.task_id: ("acme", "old")})
    ]
    (followed,) = follows.follow_queued_jobs.await_args_list
    assert followed.kwargs["withdrawing"] is False


def _clause_value(
    node: Any,
    *,
    bench: CustomBenchmark,
    member_row: CustomBenchmarkTask,
    task_row: Task | None,
) -> Any:
    """Resolve one SQLAlchemy operand against fake benchmark, member and task rows."""
    if isinstance(node, elements.BindParameter):
        return node.value
    if isinstance(node, elements.Null):
        return None
    if isinstance(node, elements.True_):
        return True
    if isinstance(node, elements.False_):
        return False
    if isinstance(node, sa.Column):
        table = getattr(node.table, "original", node.table).name
        if table == "custom_benchmarks":
            return getattr(bench, node.name)
        if table == "custom_benchmark_tasks":
            return getattr(member_row, node.name)
        if table == "tasks" and task_row is not None:
            return getattr(task_row, node.name)
    raise AssertionError(f"unexpected SQL operand: {node!r}")


def _eval_clause(
    clause: Any,
    *,
    bench: CustomBenchmark,
    member_row: CustomBenchmarkTask,
    tasks: tuple[Task, ...],
    task_row: Task | None = None,
) -> bool:
    """Evaluate a SQLAlchemy WHERE clause tree over fake rows to verify query wiring."""
    if isinstance(clause, elements.Grouping):
        return _eval_clause(
            clause.element,
            bench=bench,
            member_row=member_row,
            tasks=tasks,
            task_row=task_row,
        )
    if isinstance(clause, elements.True_):
        return True
    if isinstance(clause, elements.False_):
        return False
    if isinstance(clause, elements.BooleanClauseList):
        values = (
            _eval_clause(
                part,
                bench=bench,
                member_row=member_row,
                tasks=tasks,
                task_row=task_row,
            )
            for part in clause.clauses
        )
        if clause.operator is operators.and_:
            return all(values)
        if clause.operator is operators.or_:
            return any(values)
        raise AssertionError(f"unexpected boolean operator: {clause.operator!r}")
    if isinstance(clause, selectable.Exists):
        sub = clause.element
        tables = {
            getattr(col.table, "original", col.table).name
            for crit in sub._where_criteria
            for col in sa.sql.visitors.iterate(crit)
            if isinstance(col, sa.Column)
        }
        if "tasks" in tables:
            return any(
                all(
                    _eval_clause(
                        crit,
                        bench=bench,
                        member_row=member_row,
                        tasks=tasks,
                        task_row=candidate,
                    )
                    for crit in sub._where_criteria
                )
                for candidate in tasks
            )
        if "custom_benchmark_shares" in tables:
            return False
        raise AssertionError(f"unexpected EXISTS tables: {tables!r}")
    if isinstance(clause, elements.UnaryExpression):
        if clause.operator is operators.inv or clause.modifier is operators.inv:
            return not _eval_clause(
                clause.element,
                bench=bench,
                member_row=member_row,
                tasks=tasks,
                task_row=task_row,
            )
        raise AssertionError(f"unexpected unary expression: {clause!r}")
    if isinstance(clause, elements.BinaryExpression):
        left = _clause_value(
            clause.left, bench=bench, member_row=member_row, task_row=task_row
        )
        right = _clause_value(
            clause.right, bench=bench, member_row=member_row, task_row=task_row
        )
        if clause.operator is operators.eq:
            return bool(left == right)
        if clause.operator is operators.is_:
            return left is right
        if clause.operator is operators.is_not:
            return left is not right
        if clause.operator is operators.notin_op:
            return left not in right
        if clause.operator is operators.in_op:
            return left in right
        raise AssertionError(f"unexpected binary operator: {clause.operator!r}")
    raise AssertionError(f"unexpected SQL clause: {clause!r}")


@pytest.mark.parametrize(
    ("principal", "old_origin", "new_origin", "moves_public"),
    [
        (ADMIN, None, None, True),
        (ADMIN, GENERATED_ORIGIN_UNAPPROVED, GENERATED_ORIGIN_APPROVED, True),
        (ADMIN, GENERATED_ORIGIN_APPROVED, GENERATED_ORIGIN_UNAPPROVED, False),
        (OWNER, None, None, False),
        (OWNER, GENERATED_ORIGIN_APPROVED, GENERATED_ORIGIN_APPROVED, False),
        (OWNER, GENERATED_ORIGIN_APPROVED, GENERATED_ORIGIN_UNAPPROVED, False),
    ],
)
async def test_repoint_members_wires_sql_unapproved_check_for_published_benchmarks(
    follows: SimpleNamespace,
    notices: AsyncMock,
    principal: Any,
    old_origin: str | None,
    new_origin: str | None,
    moves_public: bool,
) -> None:
    """Repoint passes `new.task_id` to `moves_on_save` as a SQL EXISTS on
    `tasks.generated_origin`, not Python `new.generated_origin`."""
    # Leave Python `new.generated_origin` unset (`None`) to model an unrefreshed insert.
    old = task("ledger", generated_origin=old_origin)
    new = task("ledger", version=2, generated_origin=None)
    db_tasks = (
        old,
        task(
            "ledger",
            task_id=new.task_id,
            version=2,
            digest=new.digest,
            generated_origin=new_origin,
        ),
    )
    captured: list[Any] = []
    session = Session(scalars=[[]])
    real_scalars = session.scalars

    async def capture(statement: Any) -> Any:
        """Keep the benchmark-selection query passed to `session.scalars`."""
        captured.append(statement)
        return await real_scalars(statement)

    session.scalars = capture  # type: ignore[method-assign]
    await cb.repoint_members(session, principal, old, new)

    (select_stmt,) = captured
    candidates = {
        "private_live": benchmark(visibility="private"),
        "public_live": benchmark(visibility="public"),
        "public_archived": benchmark(visibility="public", archived_at=LATER),
        "public_deleting": benchmark(visibility="public", deletion_started_at=LATER),
    }
    matched = {
        label
        for label, candidate in candidates.items()
        if all(
            _eval_clause(
                crit,
                bench=candidate,
                member_row=member(candidate, 0, old),
                tasks=db_tasks,
            )
            for crit in select_stmt._where_criteria
        )
    }
    expected = {"private_live", "public_live"} if moves_public else {"private_live"}
    assert matched == expected


@pytest.mark.parametrize(
    ("fork_origin", "public_kept"),
    [
        (None, False),
        (GENERATED_ORIGIN_APPROVED, False),
        (GENERATED_ORIGIN_UNAPPROVED, True),
    ],
)
async def test_refuse_kept_wires_fork_task_id_into_moves_on_save(
    fork_origin: str | None, public_kept: bool
) -> None:
    """`_refuse_kept` passes `fork.task_id` to `moves_on_save`, so an unapproved
    generated fork in a published benchmark is treated as kept even for an admin."""
    fork = task("fork", generated_origin=None)
    db_tasks = (
        task(
            "fork",
            task_id=fork.task_id,
            digest=fork.digest,
            generated_origin=fork_origin,
        ),
    )
    captured: list[Any] = []
    session = Session(executes=[Result()])
    real_execute = session.execute

    async def capture(statement: Any, *args: Any) -> Any:
        """Keep the pinning-benchmark query passed to `session.execute`."""
        captured.append(statement)
        return await real_execute(statement, *args)

    session.execute = capture  # type: ignore[method-assign]
    await fork_updates._refuse_kept(session, ADMIN, fork)

    (select_stmt,) = captured
    candidates = {
        "private_live": benchmark(visibility="private"),
        "public_live": benchmark(visibility="public"),
    }
    kept = {
        label
        for label, candidate in candidates.items()
        if all(
            _eval_clause(
                crit,
                bench=candidate,
                member_row=member(candidate, 0, fork),
                tasks=db_tasks,
            )
            for crit in select_stmt._where_criteria
        )
    }
    assert kept == ({"public_live"} if public_kept else set())
