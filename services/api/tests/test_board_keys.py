"""Each stored board's keys open it to the accounts `zero_readable_boards` serves."""

import asyncio
from collections.abc import Collection
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analyze_board import _copied, _metric_rows, _rebuilt, _scored
from test_analyze_board_marks import _statements
from test_analyze_board_public import _board, _dataset, _group, _round
from test_analyze_judge_row_lock_order import _scene
from test_custom_benchmark_delete_api import _confirm, _preview, _seeded
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_leaderboard_model_lifetime import _setup
from test_page_keys import _DELETED, PROVIDER
from test_transaction_lock_order import _deadlocks, _waits_on_a_lock

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeBoardKey,
    AnalyzeDatasetJudgeStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzePageKey,
    CustomBenchmark,
    Identity,
    RunListAsk,
    StoredDatasetRounds,
    TaskShare,
    Trial,
    TrialMetricValue,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.routers.custom_benchmarks import remove_benchmark_share
from ge_api.services import analyze_stats, benchmark_deletion
from ge_api.services import board_keys as keys
from ge_api.services import run_list_rows as stored
from ge_api.services.analyze_stats import zero_readable_boards
from ge_api.services.board_keys import (
    board_keys,
    drain_page_key_asks,
    lock_board_keys,
    store_board_keys,
)
from ge_api.services.identity_lifecycle import IdentityLifecycle
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.services.run_visibility import EVIDENCE_KEY
from ge_api.services.score_projection import drain_queued
from ge_api.services.task_keys import SIGNED_IN_KEY
from ge_api.services.user_roles import set_role
from ge_api.testing import as_user, drain_score_queue, stored_setup, worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role

#: A contributor, an operator and a second contributor, each with a stored list.
VIEWERS = (OWNER, ADMIN, STRANGER)


async def _written(
    session: AsyncSession, board_ids: Collection[UUID]
) -> set[tuple[UUID, str]]:
    """Every stored key of *board_ids*."""
    rows = await session.execute(
        sa.select(AnalyzeBoardKey.board_id, AnalyzeBoardKey.key).where(
            AnalyzeBoardKey.board_id.in_(board_ids)
        )
    )
    return set(rows.tuples())


async def _served(
    session: AsyncSession, user: str, board_ids: Collection[UUID]
) -> set[UUID]:
    """The boards of *board_ids* holding a key of *user*'s stored list, Zero's match."""
    held = set(
        await session.scalar(sa.select(User.permissions).where(User.user_id == user))
    )
    return {board for board, key in await _written(session, board_ids) if key in held}


async def _ruled(
    session: AsyncSession, user: str, board_ids: Collection[UUID]
) -> set[UUID]:
    """The boards of *board_ids* the per-viewer rule serves *user*."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user))
    principal = Principal(user_id=user, role=role)
    return await zero_readable_boards(session, principal, set(board_ids))


async def _benchmark_boards(session: AsyncSession, benchmark) -> set[UUID]:
    """The stored boards of *benchmark*'s groups, built."""
    await drain_score_queue(session)
    built = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
    )
    boards = set(await session.scalars(built))
    assert boards
    return boards


async def test_a_benchmark_board_is_built_holding_its_owners_key_alone(
    session, users
) -> None:
    """A custom board is calculated as its owner sees it, so its build stores the
    owner's key and no audience's: an operator and another account match nothing."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)

    assert await _written(session, boards) == {(b, f"user:{OWNER}") for b in boards}
    for user in VIEWERS:
        assert await _served(session, user, boards) == await _ruled(
            session, user, boards
        )
    assert await _served(session, OWNER, boards) == boards


async def test_a_dataset_board_is_built_holding_each_audience_the_rule_serves(
    session, users
) -> None:
    """A public group's board holds the signed-in and operator keys; a custom group's
    holds its creator's key alone."""
    dataset, members, _families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator=ADMIN)
    await _round(session, members)
    await drain_score_queue(session)
    open_board = (await _board(session, dataset, public)).board_id
    own_board = (await _board(session, dataset, custom)).board_id
    ids = [open_board, own_board]

    written = await _written(session, ids)
    assert {(open_board, SIGNED_IN_KEY), (open_board, EVIDENCE_KEY)} <= written
    assert {key for board, key in written if board == own_board} == {f"user:{ADMIN}"}
    for user in VIEWERS:
        assert await _served(session, user, ids) == await _ruled(session, user, ids)
    assert await _served(session, STRANGER, ids) == set(ids) - {own_board}


async def test_the_status_read_says_replicated_by_the_stored_keys(
    client, session, users
) -> None:
    """The page waits for the replica only when Zero will answer: the status's
    `replicated` is the stored keys' match, false once the board holds none."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    path = f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/status"

    async def replicated() -> bool:
        """What the owner's status read says."""
        response = await client.get(
            path, params={"group_id": str(LEGACY_GROUP_ID)}, headers=as_user(OWNER)
        )
        assert response.status_code == 200, response.text
        return response.json()["replicated"]

    assert await replicated() is True
    await session.execute(
        sa.delete(AnalyzeBoardKey).where(AnalyzeBoardKey.board_id.in_(boards))
    )
    # The rule still serves the owner: with no stored key the page is sent to REST.
    assert await _ruled(session, OWNER, boards) == boards
    assert await replicated() is False


async def test_a_trial_whose_keys_change_has_its_boards_asked_in_the_same_pass(
    session, users
) -> None:
    """A task another contributor turns private asks for its runs; the pass that
    changes their trials' keys asks the rule for the boards covering them, both ways."""
    benchmark, tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    assert await _served(session, OWNER, boards) == boards

    # The owner would now read this member aliased, so the rule serves it no board.
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    assert await _ruled(session, OWNER, boards) == set()
    assert await _served(session, OWNER, boards) == boards
    await stored.drain_run_asks(factory)
    assert await _written(session, boards) == set()

    # Listed, every account reads the member again, and the pass gives the key back.
    tasks[0].visibility, tasks[0].state = TaskVisibility.LISTED, ReviewState.ACCEPTED
    tasks[0].provenance = TaskProvenance.CONTRIBUTED
    await session.flush()
    await stored.drain_run_asks(factory)
    assert await _served(session, OWNER, boards) == boards


async def test_a_run_that_cannot_be_rewritten_takes_its_boards_keys_when_withheld(
    session, users, monkeypatch
) -> None:
    """A run whose rewrite fails is withheld with its trial keys, maybe for long: the
    withholding itself asks the rule for the boards covering it."""
    benchmark, tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    factory = worker_sessions(session)
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    store = stored.store_trial_keys

    async def breaks(_db, _job_ids=None):
        """Fail every key write."""
        raise RuntimeError("the key write broke")

    monkeypatch.setattr(stored, "store_trial_keys", breaks)
    assert await stored.drain_run_asks(factory) == (True, True)
    assert await _written(session, boards) == set()

    monkeypatch.setattr(stored, "store_trial_keys", store)
    assert await stored.drain_run_asks(factory) == (True, False)
    assert await _written(session, boards) == set()


async def test_starting_a_benchmarks_deletion_drops_its_boards_keys(
    client, session, users
) -> None:
    """A delete that leaves the benchmark archived over another account's runs keeps
    its board rows; the rule serves none of them, so the delete drops their keys."""
    benchmark, _tasks, _group_row = await _seeded(session, submitted_by=STRANGER)
    boards = await _benchmark_boards(session, benchmark)
    await store_board_keys(session, boards)
    before = await _written(session, boards)
    assert before == await board_keys(session, boards) and before

    token = (await _preview(client, benchmark)).json()["preview_token"]
    confirmed = await _confirm(client, benchmark, token)

    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["outcome"] == "archived"
    kept = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.board_id.in_(boards)
    )
    assert set(await session.scalars(kept)) == boards
    assert await _written(session, boards) == set()


async def test_worker_start_writes_every_boards_keys(session, users) -> None:
    """The table starts empty and no ask names a board, so worker start makes every
    stored board's keys the rule's and removes a key the rule does not give."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    calculated = await board_keys(session, boards)
    assert calculated == {(b, f"user:{OWNER}") for b in boards}
    # Worker start is its own transaction; here the fixture's asks share this one.
    await session.execute(sa.delete(RunListAsk))
    await session.execute(sa.delete(AnalyzeBoardKey))
    stray = next(iter(boards))
    session.add(AnalyzeBoardKey(board_id=stray, key=SIGNED_IN_KEY))
    await session.flush()

    await stored.ask_for_stale_rows(worker_sessions(session))

    assert await _written(session, boards) == calculated


async def test_worker_start_drops_more_keys_than_one_statement_binds(session) -> None:
    """asyncpg binds at most 32767 parameters: the start pass asks the rule for every
    board and drops every stray key in array binds, however many there are."""
    await session.execute(
        sa.text(
            "INSERT INTO analyze_board_keys (board_id, key) SELECT "
            "gen_random_uuid(), 'audience:signed_in' FROM generate_series(1, 40000)"
        )
    )

    await store_board_keys(session)

    assert await session.scalar(sa.select(sa.func.count(AnalyzeBoardKey.key))) == 0


async def test_keys_that_stay_are_not_written_again(session, users) -> None:
    """Zero is told of every row write, so a pass that changes nothing writes none:
    each key row keeps its row version."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    version = sa.text(
        "SELECT board_id, key, xmin::text, ctid::text FROM analyze_board_keys"
    )
    before = (await session.execute(version)).all()
    assert before

    await store_board_keys(session, boards)
    await store_board_keys(session)

    assert (await session.execute(version)).all() == before


async def test_deleting_a_board_row_deletes_its_keys(session, users) -> None:
    """A key row carries only its board's id, so the board row's delete trigger
    removes it with the parts."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    assert await _written(session, boards)

    await session.execute(
        sa.delete(AnalyzeGroupStats).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )

    assert await _written(session, boards) == set()


@pytest.mark.parametrize("user", VIEWERS)
async def test_an_account_the_rule_serves_no_board_matches_no_stored_key(
    session, users, user
) -> None:
    """A deactivated account's stored list is empty, so no stored key opens a board
    to it, whatever the board holds."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    await session.execute(
        sa.update(User).where(User.user_id == user).values(is_active=False)
    )

    assert await _served(session, user, boards) == set()


@pytest.mark.parametrize("audience", ["benchmark", "public", "custom"])
async def test_a_model_setup_board_is_built_holding_the_keys_the_rule_serves(
    session, users, audience
) -> None:
    """A benchmark setup's board holds its benchmark owner's key alone, a personal
    dataset setup's its creator's alone, and a public one's both audience keys too."""
    actor, context = await _setup(session, audience)
    board = {(await stored_setup(session, context.row)).board_id}
    own = f"user:{OWNER if audience == 'benchmark' else actor.user_id}"
    audiences = {SIGNED_IN_KEY, EVIDENCE_KEY} if audience == "public" else set()

    assert {key for _board_id, key in await _written(session, board)} == {
        own,
        *audiences,
    }
    for user in (OWNER, STRANGER, actor.user_id):
        assert await _served(session, user, board) == await _ruled(session, user, board)


async def test_a_role_change_asks_the_rule_for_the_accounts_own_boards(
    session, users
) -> None:
    """The rule reads the owner's role: an operator reads a member a contributor
    reads aliased, so a promotion gives the board its key and a demotion takes it."""
    benchmark, tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    await store_board_keys(session, boards)
    assert await _written(session, boards) == set()

    await set_role(session, OWNER, Role.ADMIN)
    assert await _ruled(session, OWNER, boards) == boards
    assert await _served(session, OWNER, boards) == boards

    await set_role(session, OWNER, Role.CONTRIBUTOR)
    assert await _written(session, boards) == set()


async def test_a_revoked_task_share_takes_the_key_at_the_boards_rebuild(
    session, users
) -> None:
    """The owner's own trial keeps its keys when a member's author revokes the share,
    so no run pass asks; the revoke marks the board and its rebuild drops the key."""
    benchmark, tasks, _group_row = await _scored(session)
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.SHARED
    share = TaskShare(task_id=tasks[0].task_id, user_id=OWNER, granted_by=STRANGER)
    session.add(share)
    await session.flush()
    boards = await _benchmark_boards(session, benchmark)
    assert await _served(session, OWNER, boards) == boards

    await session.delete(share)
    await session.flush()
    assert await _ruled(session, OWNER, boards) == set()
    await drain_score_queue(session)

    assert await _written(session, boards) == set()


async def test_a_key_landed_while_a_deletion_purges_is_gone_when_it_answers(
    client, session, users, monkeypatch
) -> None:
    """A write that read the rule before the deletion's start committed can land its
    key after the drop: the delete asks the rule again once its purge returns."""
    benchmark, _tasks, _group_row = await _seeded(session, submitted_by=STRANGER)
    boards = await _benchmark_boards(session, benchmark)
    before = await _written(session, boards)
    assert before
    token = (await _preview(client, benchmark)).json()["preview_token"]
    purge = benchmark_deletion.delete_owned_runs

    async def late(db, *args, **named):
        """Purge, then land the keys a writer read before the start committed."""
        outcome = await purge(db, *args, **named)
        await db.execute(
            insert(AnalyzeBoardKey),
            [{"board_id": board, "key": key} for board, key in before],
        )
        return outcome

    monkeypatch.setattr(benchmark_deletion, "delete_owned_runs", late)
    confirmed = await _confirm(client, benchmark, token)

    assert confirmed.status_code == 200, confirmed.text
    assert await _written(session, boards) == set()


async def test_a_key_write_waits_for_the_write_that_read_the_rule_before_it(
    isolated_engine, monkeypatch
) -> None:
    """A board with no key yet: a write that read the old rule and a later one that
    reads the narrowed rule share a lock, so the old answer is not stored last."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, _extra, _digest = await _scene(plain)
    await analyze_stats.rebuild_benchmark(factory, benchmark_id)
    built = sa.select(AnalyzeGroupStats.board_id).where(
        AnalyzeGroupStats.benchmark_id == benchmark_id
    )
    async with plain() as seed:
        boards = set(await seed.scalars(built))
        assert await _written(seed, boards)
        await seed.execute(sa.delete(AnalyzeBoardKey))
        await seed.commit()
    reached, release = asyncio.Event(), asyncio.Event()
    real = keys.board_keys

    async def paused(session, board_ids):
        """Hold the first write after its rule read; later ones read straight on."""
        want = await real(session, board_ids)
        if not reached.is_set():
            reached.set()
            await release.wait()
        return want

    async def write() -> None:
        """One key write of the boards, in its own commit."""
        async with plain() as session, session.begin():
            await store_board_keys(session, boards)

    monkeypatch.setattr(keys, "board_keys", paused)
    first = asyncio.create_task(write())
    second = None
    try:
        await asyncio.wait_for(reached.wait(), 60)
        async with plain() as session, session.begin():
            await session.execute(
                sa.update(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark_id)
                .values(deletion_started_at=datetime.now(UTC))
            )
        second = asyncio.create_task(write())
        async with plain() as observer:
            await _waits_on_a_lock(observer, second)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 60)
    finally:
        release.set()
        tasks = [task for task in (first, second) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    async with plain() as check:
        assert await _written(check, boards) == set()


async def _demoted(plain, user: str) -> None:
    """Demote *user* in one commit, which narrows its stored list."""
    async with plain() as session, session.begin():
        await set_role(session, user, Role.CONTRIBUTOR)


async def _tombstoned(plain, _user: str) -> None:
    """Read the deletion of the account's identity, which empties its stored list."""
    feed = AsyncMock(return_value=[_DELETED])
    await IdentityLifecycle(plain, PROVIDER).reconcile(feed)


@pytest.mark.parametrize("narrow", [_demoted, _tombstoned])
async def test_a_commit_that_narrows_a_list_locks_before_it_drops_the_accounts_keys(
    isolated_engine, narrow
) -> None:
    """A commit that narrows a list and then keys the account's boards waits for a key
    write in flight holding none of the account's keys, so that write deletes one."""
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    user, board = "narrowed-operator", uuid4()
    own = AnalyzePageKey.key == f"user:{user}"
    async with plain() as seed, seed.begin():
        seed.add(User(user_id=user, role=Role.ADMIN))
        await seed.flush()
        seed.add(Identity(provider=PROVIDER, subject="user_owner", user_id=user))
        seed.add(AnalyzePageKey(board_id=board, page_id=uuid4(), key=f"user:{user}"))
    pending = None
    try:
        with _deadlocks(isolated_engine) as deadlocks:
            async with plain() as writer, writer.begin():
                await lock_board_keys(writer)
                pending = asyncio.create_task(narrow(plain, user))
                async with plain() as observer:
                    await _waits_on_a_lock(observer, pending)
                # Review finding shown invalid (2026-11-30): a commit that locks only
                # after its write also waits here, but its trigger then holds this row,
                # so the delete below deadlocks (40P01) and both cases fail.
                # As a rebuild that replaced the page drops its old version's keys.
                await writer.execute(sa.delete(AnalyzePageKey).where(own))
            await asyncio.wait_for(pending, 30)
        assert deadlocks == []
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    async with plain() as check:
        assert await check.scalar(sa.select(sa.func.count()).where(own)) == 0


async def _shared(plain, owner: str, user: str) -> UUID:
    """Commit a private benchmark of *owner* shared with *user*; returns its id."""
    async with plain() as seed, seed.begin():
        benchmark = CustomBenchmark(
            owner_id=owner,
            name=f"shared-{uuid4().hex}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        seed.add(benchmark)
        await seed.flush()
        seed.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=user,
                can_edit=False,
                granted_by=owner,
            )
        )
    return benchmark.benchmark_id


async def _revoked(plain, benchmark_id: UUID, owner: str, user: str) -> None:
    """Revoke *user*'s share as its owner's request does, which narrows their list."""
    manager = Principal(user_id=owner, role=Role.CONTRIBUTOR)
    async with plain() as session:
        await remove_benchmark_share(benchmark_id, user, manager, session)


async def test_a_revoked_share_waits_for_a_key_write_in_flight_and_takes_its_key(
    isolated_engine,
) -> None:
    """A revoke waits for a key write that read the grant before it, so the key that
    write commits is there for the revoke's own statement to drop."""
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, user = "share-owner", "share-reader"
    own = AnalyzePageKey.key == f"user:{user}"
    async with plain() as seed, seed.begin():
        seed.add_all(
            User(user_id=name, role=Role.CONTRIBUTOR) for name in (owner, user)
        )
    benchmark_id = await _shared(plain, owner, user)
    pending = None
    try:
        with _deadlocks(isolated_engine) as deadlocks:
            async with plain() as writer, writer.begin():
                await lock_board_keys(writer)
                pending = asyncio.create_task(
                    _revoked(plain, benchmark_id, owner, user)
                )
                async with plain() as observer:
                    await _waits_on_a_lock(observer, pending)
                # The key this write calculated while the grant still stood.
                late = AnalyzePageKey(
                    board_id=uuid4(), page_id=uuid4(), key=f"user:{user}"
                )
                writer.add(late)
            await asyncio.wait_for(pending, 30)
        assert deadlocks == []
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    async with plain() as check:
        assert await check.scalar(sa.select(sa.func.count()).where(own)) == 0


async def _stored_and_shared(isolated_engine) -> tuple[async_sessionmaker, UUID, UUID]:
    """Commit the owner's stored board and a second account's benchmark shared with the
    owner, keys settled; returns a session factory, that benchmark and the board."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, _extra, _digest = await _scene(plain)
    await analyze_stats.rebuild_benchmark(factory, benchmark_id)
    async with plain() as seed, seed.begin():
        seed.add(User(user_id=STRANGER, role=Role.CONTRIBUTOR))
    shared = await _shared(plain, STRANGER, OWNER)
    await drain_page_key_asks(plain)
    async with plain() as read:
        board = await read.scalar(
            sa.select(AnalyzeGroupStats.board_id)
            .where(AnalyzeGroupStats.benchmark_id == benchmark_id)
            .limit(1)
        )
    return plain, shared, board


async def test_a_revoke_passes_a_key_row_another_write_holds_and_its_pass_settles_it(
    isolated_engine,
) -> None:
    """A revoke does not wait for a row of the account's that an unlocked drop holds: it
    leaves that row, and the pass it asks for makes the board's keys the rule's."""
    plain, shared, board = await _stored_and_shared(isolated_engine)
    late = uuid4()
    stale = sa.and_(
        AnalyzePageKey.page_id == late, AnalyzePageKey.key == f"user:{OWNER}"
    )
    held = sa.select(sa.func.count()).where(stale)
    on_board = sa.select(AnalyzePageKey.page_id, AnalyzePageKey.key).where(
        AnalyzePageKey.board_id == board
    )
    async with plain() as seed, seed.begin():
        settled = set((await seed.execute(on_board)).tuples())
        # A key of the owner's board for a page it does not store, as a late write's.
        seed.add(AnalyzePageKey(board_id=board, page_id=late, key=f"user:{OWNER}"))
    async with plain() as holder, holder.begin():
        await holder.execute(
            sa.select(AnalyzePageKey.key).where(stale).with_for_update()
        )
        await asyncio.wait_for(_revoked(plain, shared, STRANGER, OWNER), 30)
        async with plain() as check:
            assert await check.scalar(held) == 1
    assert await drain_page_key_asks(plain) == (True, False)
    async with plain() as check:
        assert await check.scalar(held) == 0
        assert set((await check.execute(on_board)).tuples()) == settled


async def test_a_revoke_passes_a_board_key_another_write_holds_and_its_pass_keeps_it(
    isolated_engine,
) -> None:
    """A revoke does not wait for a board key of the account's that another write
    holds: it leaves that row, and the pass it asks for leaves the board its keys."""
    plain, shared, board = await _stored_and_shared(isolated_engine)
    own = sa.and_(
        AnalyzeBoardKey.board_id == board, AnalyzeBoardKey.key == f"user:{OWNER}"
    )
    on_board = sa.select(AnalyzeBoardKey.key).where(AnalyzeBoardKey.board_id == board)
    async with plain() as read:
        settled = set(await read.scalars(on_board))
    assert f"user:{OWNER}" in settled
    async with plain() as holder, holder.begin():
        await holder.execute(
            sa.select(AnalyzeBoardKey.key).where(own).with_for_update()
        )
        await asyncio.wait_for(_revoked(plain, shared, STRANGER, OWNER), 30)
    assert await drain_page_key_asks(plain) == (True, False)
    async with plain() as check:
        assert set(await check.scalars(on_board)) == settled


@pytest.mark.parametrize("named", ["public-benchmarks", "board-keys"])
async def test_an_account_named_like_a_stand_in_changes_no_audiences_boards(
    session, users, named
) -> None:
    """The names the stand-in readers once had are open to any account: one that
    takes a name keeps its own group to itself and costs no public board its keys."""
    session.add(User(user_id=named, role=Role.ADMIN))
    await session.flush()
    dataset, members, _families = await _dataset(session)
    public = await _group(session, dataset, members)
    custom = await _group(session, dataset, members, kind="custom", creator=named)
    await _round(session, members)
    await drain_score_queue(session)
    open_board = (await _board(session, dataset, public)).board_id
    own_board = (await _board(session, dataset, custom)).board_id

    assert await _written(session, [open_board, own_board]) == {
        (open_board, SIGNED_IN_KEY),
        (open_board, EVIDENCE_KEY),
        (own_board, f"user:{named}"),
    }


async def test_a_covering_write_asks_the_boards_of_every_registry_table(
    session, users
) -> None:
    """The covering write lists boards from the board registry's tables: a key left on
    a dataset's rounds header board, which the rule serves no one, goes at its ask."""
    dataset, members, _families = await _dataset(session)
    await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    header = (await session.scalars(sa.select(StoredDatasetRounds))).one()
    assert header.trial_ids
    session.add(AnalyzeBoardKey(board_id=header.board_id, key=SIGNED_IN_KEY))
    await session.flush()

    await keys.store_covering_board_keys(session, header.trial_ids)

    assert await _written(session, [header.board_id]) == set()


@pytest.mark.parametrize("kind", ["group", "setup"])
async def test_an_accounts_ask_names_its_dataset_group_and_model_setup_boards(
    session, users, kind
) -> None:
    """A role change asks for the account's boards of every kind: its custom dataset
    group's or model setup's board gets its key back, and at no other account's ask."""
    if kind == "group":
        dataset, members, _families = await _dataset(session)
        custom = await _group(session, dataset, members, kind="custom", creator=ADMIN)
        await _round(session, members)
        await drain_score_queue(session)
        board, creator = (await _board(session, dataset, custom)).board_id, ADMIN
    else:
        actor, context = await _setup(session, "custom")
        board = (await stored_setup(session, context.row)).board_id
        creator = actor.user_id
    own = {(board, f"user:{creator}")}
    assert await _written(session, [board]) == own
    await session.execute(sa.delete(AnalyzeBoardKey))

    await keys.store_account_board_keys(session, OWNER if creator != OWNER else ADMIN)
    assert await _written(session, [board]) == set()

    await keys.store_account_board_keys(session, creator)
    assert await _written(session, [board]) == own


async def test_a_write_lists_its_boards_once_a_build_storing_one_has_committed(
    isolated_engine, monkeypatch
) -> None:
    """A build holds the key lock with its board's trials uncommitted and the old rule
    read; a write naming boards by trial waits for it, so it finds and narrows it."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    plain = async_sessionmaker(isolated_engine, expire_on_commit=False)
    benchmark_id, _extra, _digest = await _scene(plain)
    async with plain() as seed:
        trials = set(await seed.scalars(sa.select(Trial.trial_id)))
    reached, release = asyncio.Event(), asyncio.Event()
    real = keys.board_keys

    async def paused(session, board_ids):
        """Hold the build after its first rule read; later reads go straight on."""
        want = await real(session, board_ids)
        if not reached.is_set():
            reached.set()
            await release.wait()
        return want

    async def ask() -> None:
        """The write that lists its boards by the trials they cover."""
        async with plain() as session, session.begin():
            await keys.store_covering_board_keys(session, trials)

    monkeypatch.setattr(keys, "board_keys", paused)
    build = asyncio.create_task(analyze_stats.rebuild_benchmark(factory, benchmark_id))
    second = None
    try:
        await asyncio.wait_for(reached.wait(), 60)
        async with plain() as session, session.begin():
            await session.execute(
                sa.update(CustomBenchmark)
                .where(CustomBenchmark.benchmark_id == benchmark_id)
                .values(deletion_started_at=datetime.now(UTC))
            )
        second = asyncio.create_task(ask())
        async with plain() as observer:
            await _waits_on_a_lock(observer, second)
        release.set()
        await asyncio.wait_for(asyncio.gather(build, second), 60)
    finally:
        release.set()
        tasks = [task for task in (build, second) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    async with plain() as check:
        boards = set(await check.scalars(keys._benchmark_boards(benchmark_id)))
        assert boards
        assert await _written(check, boards) == set()


@pytest.mark.parametrize(
    ("write", "names"),
    [
        ("store_board_keys", "boards"),
        ("store_board_keys", "every"),
        ("store_covering_board_keys", "trials"),
        ("store_job_board_keys", "jobs"),
        ("store_benchmark_board_keys", "benchmark"),
        ("store_account_board_keys", "account"),
    ],
)
async def test_a_key_write_locks_once_before_it_reads(
    session, users, write, names
) -> None:
    """Each entry point, a worker start's pass over every board too, sends the lock
    statement once and first, so it lists its boards or trials only under the lock."""
    benchmark, _tasks, _group_row = await _scored(session)
    boards = await _benchmark_boards(session, benchmark)
    covered = (await session.execute(sa.select(Trial.trial_id, Trial.job_id))).all()
    named = {
        "boards": boards,
        "every": None,
        "trials": {trial for trial, _job in covered},
        "jobs": {job for _trial, job in covered},
        "benchmark": benchmark.benchmark_id,
        "account": OWNER,
    }
    await session.execute(sa.delete(AnalyzeBoardKey))

    with _statements(session) as seen:
        await getattr(keys, write)(session, named[names])

    locks = [at for at, sent in enumerate(seen) if "pg_advisory_xact_lock" in sent]
    assert locks == [0]
    assert await _written(session, boards) == {(b, f"user:{OWNER}") for b in boards}


async def test_a_benchmarks_judge_board_holds_its_owners_key_until_a_trial_narrows(
    session, users
) -> None:
    """Two graders of one case pair into the benchmark's judge board, which holds its
    owner's key alone; the pass that narrows a covered trial takes the key."""
    benchmark, tasks, _group_row = await _scored(session)
    await drain_score_queue(session)
    tasks[0].case_key = tasks[1].case_key = "case-1"
    for model, (first, second) in (("model-a", (0.9, 0.8)), ("model-b", (0.2, 0.3))):
        recall, review, _ = await _metric_rows(session, model, "input_tokens")
        session.add(_copied(recall, "reward:recall", first))
        session.add(_copied(review, "reward:review", second))
    await session.flush()
    await _rebuilt(session, benchmark)
    factory = worker_sessions(session)
    judge = await session.get(AnalyzeJudgeStats, benchmark.benchmark_id)
    assert judge is not None and judge.trial_ids
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    assert await _written(session, [judge.board_id]) == {
        (judge.board_id, f"user:{OWNER}")
    }

    # The owner would now read this member aliased, so the rule serves it no board.
    tasks[0].contributor_id, tasks[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    await stored.drain_run_asks(factory)

    assert await _written(session, [judge.board_id]) == set()


async def test_a_datasets_judge_board_holds_both_audience_keys_until_a_trial_narrows(
    session, users
) -> None:
    """Two graders of one case pair into the dataset's judge board, which holds the
    signed-in and operator keys; the pass that narrows a covered trial rewrites them."""
    dataset, members, _families = await _dataset(session)
    public = await _group(session, dataset, members)
    members[0].case_key = members[1].case_key = "case-1"
    trials = await _round(session, members)
    await drain_score_queue(session)
    for (trial, _job), grader in zip(trials, ("recall", "review"), strict=True):
        [row, *_] = await session.scalars(
            sa.select(TrialMetricValue).where(TrialMetricValue.trial_id == trial)
        )
        session.add(_copied(row, f"reward:{grader}", 0.5))
    await session.flush()
    factory = worker_sessions(session)
    await analyze_stats.mark_dataset_boards(session, dataset, {public})
    await analyze_stats.rebuild_dataset(factory, dataset)
    judge = await session.get(AnalyzeDatasetJudgeStats, dataset)
    assert judge is not None and judge.trial_ids
    await drain_queued(factory)
    await stored.drain_run_asks(factory)
    assert await _written(session, [judge.board_id]) == {
        (judge.board_id, SIGNED_IN_KEY),
        (judge.board_id, EVIDENCE_KEY),
    }

    # A contributor would now read this member aliased; an operator reads it whole.
    members[0].contributor_id, members[0].visibility = STRANGER, TaskVisibility.PRIVATE
    await session.flush()
    await stored.drain_run_asks(factory)

    assert await _written(session, [judge.board_id]) == {(judge.board_id, EVIDENCE_KEY)}
