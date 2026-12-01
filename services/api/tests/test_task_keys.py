"""Each task's stored keys open it to the accounts `task_access.visible_to` does."""

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from run_group_summary_support import _migration
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import Task, TaskKey, TaskRunReturn, TaskShare, User
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkShare,
    CustomBenchmarkTask,
)
from ge_api.services import task_keys as stored
from ge_api.services.task_access import visible_to
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

AUTHOR, SHAREE, GRANTEE = "keys-author", "keys-sharee", "keys-grantee"
STRANGER, LAB, DEV, ADMIN = "keys-stranger", "keys-lab", "keys-dev", "keys-admin"
VIEWERS = {
    AUTHOR: Role.CONTRIBUTOR,
    SHAREE: Role.CONTRIBUTOR,
    GRANTEE: Role.CONTRIBUTOR,
    STRANGER: Role.CONTRIBUTOR,
    LAB: Role.LAB,
    DEV: Role.DEV,
    ADMIN: Role.ADMIN,
}
#: A published benchmark's columns and an unpublished one's, as the routes write them.
PUBLIC = {"visibility": "public", "published_at": datetime(2026, 11, 1, tzinfo=UTC)}
UNPUBLISHED = {"visibility": "private", "published_at": None}
#: Every task the world below stores, by the name the tests use for it.
World = dict[str, UUID]
#: The revision that creates `task_keys`, for its own backfill statement.
MIGRATION = _migration(
    Path(__file__).parents[1] / "migrations/versions/20261129_task_keys.py"
)


async def _accounts(session: AsyncSession) -> None:
    """Store every viewer with its role."""
    session.add_all(User(user_id=user, role=role) for user, role in VIEWERS.items())
    await session.flush()


async def _task(session: AsyncSession, **fields: object) -> Task:
    """Store one private draft of the author's, changed by *fields*."""
    values = {
        "org": "keys",
        "name": f"task-{uuid4().hex[:10]}",
        "version": 1,
        "digest": f"sha256:{uuid4().hex}{uuid4().hex}",
        "contributor_id": AUTHOR,
        "title": "Keys",
        "domain": "office",
        "state": ReviewState.DRAFT,
        "visibility": TaskVisibility.PRIVATE,
        **fields,
    }
    task = Task(**values)
    session.add(task)
    await session.flush()
    return task


async def _benchmark(session: AsyncSession, *members: Task, **fields: object) -> UUID:
    """Store a benchmark of the author's holding *members*, changed by *fields*."""
    benchmark = CustomBenchmark(
        owner_id=AUTHOR,
        name=f"Keys {uuid4()}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        **fields,
    )
    session.add(benchmark)
    await session.flush()
    await _join(session, benchmark.benchmark_id, *members)
    return benchmark.benchmark_id


async def _join(session: AsyncSession, benchmark_id: UUID, *members: Task) -> None:
    """Add *members* to the benchmark, as an append writes them."""
    session.add_all(
        CustomBenchmarkTask(
            benchmark_id=benchmark_id,
            ordinal=ordinal,
            task_id=task.task_id,
            task_digest=task.digest,
        )
        for ordinal, task in enumerate(members)
    )
    await session.flush()


async def _grant(session: AsyncSession, benchmark_id: UUID) -> None:
    """Share the benchmark with the grantee."""
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id, user_id=GRANTEE, granted_by=AUTHOR
        )
    )
    await session.flush()


async def _share(session: AsyncSession, task: Task, user_id: str = SHAREE) -> None:
    """Share the task with one account."""
    session.add(TaskShare(task_id=task.task_id, user_id=user_id, granted_by=AUTHOR))
    await session.flush()


async def _returned(session: AsyncSession, fork: Task, parent: Task) -> None:
    """Record that the fork's runs were returned to *parent*."""
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            fork_digest=fork.digest,
            parent_task_id=parent.task_id,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )
    await session.flush()


async def _world(session: AsyncSession) -> World:
    """Store one task of every kind the rule tells apart, and their benchmarks."""
    await _accounts(session)
    curated = await _task(session, visibility=TaskVisibility.BENCHMARK)
    listed = await _task(
        session, visibility=TaskVisibility.LISTED, state=ReviewState.ACCEPTED
    )
    awaiting = await _task(
        session, visibility=TaskVisibility.LISTED, state=ReviewState.SUBMITTED
    )
    shared = await _task(session, visibility=TaskVisibility.SHARED)
    unshared = await _task(session)
    for task in (shared, unshared):
        await _share(session, task)
    granted, published, archived = [await _task(session) for _ in range(3)]
    unapproved = await _task(session, generated_origin="unapproved")
    fork, orphan, hidden = [await _task(session) for _ in range(3)]
    await _returned(session, fork, curated)
    await _returned(session, orphan, hidden)
    await _grant(session, await _benchmark(session, granted, unapproved))
    await _benchmark(session, published, unapproved, **PUBLIC)
    old = await _benchmark(session, archived, **PUBLIC, archived_at=datetime.now(UTC))
    await _grant(session, old)
    tasks = {
        "private": await _task(session),
        "curated": curated,
        "listed": listed,
        "awaiting": awaiting,
        "shared": shared,
        "unshared": unshared,
        "granted": granted,
        "published": published,
        "archived": archived,
        "unapproved": unapproved,
        "fork": fork,
        "orphan": orphan,
        "hidden": hidden,
    }
    return {name: task.task_id for name, task in tasks.items()}


async def _opened(session: AsyncSession, user_id: str) -> set[UUID]:
    """The tasks one of whose stored keys the account's stored list holds."""
    held = await session.scalar(
        sa.select(User.permissions).where(User.user_id == user_id)
    )
    rows = await session.scalars(
        sa.select(TaskKey.task_id).where(TaskKey.key.in_(held)).distinct()
    )
    return set(rows)


async def _readable(session: AsyncSession, user_id: str) -> set[UUID]:
    """The tasks the live rule lets the account read."""
    principal = Principal(user_id=user_id, role=VIEWERS[user_id])
    return set(
        await session.scalars(sa.select(Task.task_id).where(visible_to(principal)))
    )


async def _agree(session: AsyncSession) -> None:
    """Every viewer's stored keys open exactly the tasks the live rule does."""
    for user_id in VIEWERS:
        opened, readable = (
            await _opened(session, user_id),
            await _readable(session, user_id),
        )
        assert opened == readable, user_id


async def _keys(session: AsyncSession, task_id: UUID) -> set[str]:
    """The task's stored keys."""
    return set(
        await session.scalars(sa.select(TaskKey.key).where(TaskKey.task_id == task_id))
    )


def _named(world: World, *names: str) -> set[UUID]:
    """The ids of the world's tasks called *names*."""
    return {world[name] for name in names}


async def test_stored_keys_open_each_task_to_the_accounts_the_rule_does(
    session,
) -> None:
    """Each kind of task is opened by its keys to the accounts `visible_to` lets read
    it: every account, operators, its author, its sharee and a benchmark's grantee."""
    world = await _world(session)

    await _agree(session)
    everyone = _named(world, "curated", "listed", "published", "fork")
    assert await _opened(session, STRANGER) == everyone
    assert await _opened(session, LAB) == everyone
    assert await _opened(session, SHAREE) == everyone | _named(world, "shared")
    assert await _opened(session, GRANTEE) == everyone | _named(
        world, "granted", "archived"
    )
    for operator in (DEV, ADMIN, AUTHOR):
        assert await _opened(session, operator) == set(world.values())


async def test_a_task_every_account_reads_holds_one_key_and_a_private_one_its_readers(
    session,
) -> None:
    """Every task holds the operators' key; one every account reads adds only
    `audience:signed_in`, any other its author and each share and benchmark."""
    world = await _world(session)
    benchmark = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == world["granted"]
        )
    )

    opened = {"audience:evidence", "audience:signed_in"}
    for name in ("curated", "listed", "published", "fork"):
        assert await _keys(session, world[name]) == opened, name
    private = {"audience:evidence", f"user:{AUTHOR}"}
    for name in ("private", "awaiting", "unshared", "unapproved", "orphan", "hidden"):
        assert await _keys(session, world[name]) == private, name
    assert await _keys(session, world["shared"]) == private | {f"user:{SHAREE}"}
    assert await _keys(session, world["granted"]) == private | {f"bench:{benchmark}"}


async def test_a_deactivated_account_opens_no_task(session) -> None:
    """An account switched off holds no key, so no stored key opens a task to it."""
    await _world(session)

    await session.execute(
        sa.update(User).where(User.user_id == STRANGER).values(is_active=False)
    )

    assert await _opened(session, STRANGER) == set()


async def test_a_task_share_opens_the_task_and_its_revoke_closes_it(session) -> None:
    """A share row's insert and delete each rewrite its task's keys in that write."""
    world = await _world(session)

    await session.execute(sa.delete(TaskShare).where(TaskShare.user_id == SHAREE))
    await _agree(session)
    assert world["shared"] not in await _opened(session, SHAREE)

    shared = await session.get(Task, world["shared"])
    await _share(session, shared, STRANGER)
    await _agree(session)
    assert world["shared"] in await _opened(session, STRANGER)


async def test_a_change_of_visibility_or_approval_rewrites_the_task(session) -> None:
    """A task's own update moves its keys: shared to private closes it to its sharee,
    private to shared opens it, and an approval opens a member."""
    world = await _world(session)

    for name, visibility in (("shared", "PRIVATE"), ("unshared", "SHARED")):
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == world[name])
            .values(visibility=TaskVisibility[visibility])
        )
    await _agree(session)
    assert await _opened(session, SHAREE) & _named(world, "shared", "unshared") == (
        _named(world, "unshared")
    )

    await session.execute(
        sa.update(Task)
        .where(Task.task_id == world["unapproved"])
        .values(generated_origin="approved")
    )
    await _agree(session)
    assert world["unapproved"] in await _opened(session, STRANGER)
    assert world["unapproved"] in await _opened(session, GRANTEE)


async def test_a_review_decision_on_a_listed_task_rewrites_it(session) -> None:
    """A listed task's review state moves its keys: accepted opens it to every account,
    and a later rejection leaves it to its author again."""
    world = await _world(session)
    assert world["awaiting"] not in await _opened(session, STRANGER)

    for state, opens in ((ReviewState.ACCEPTED, True), (ReviewState.REJECTED, False)):
        await session.execute(
            sa.update(Task).where(Task.task_id == world["awaiting"]).values(state=state)
        )
        await _agree(session)
        assert (world["awaiting"] in await _opened(session, STRANGER)) is opens, state


async def test_publishing_unpublishing_and_archiving_rewrite_the_members(
    session,
) -> None:
    """A benchmark's own update rewrites every member: unpublished or archived closes
    them to the accounts with no grant, and published opens them again."""
    world = await _world(session)
    benchmark = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == world["published"]
        )
    )

    for change in (
        UNPUBLISHED,
        {**PUBLIC, "archived_at": datetime.now(UTC)},
        {"archived_at": None, "deletion_started_at": datetime.now(UTC)},
    ):
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark)
            .values(**change)
        )
        await _agree(session)
        assert world["published"] not in await _opened(session, STRANGER), change

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark)
        .values(deletion_started_at=None)
    )
    await _agree(session)
    assert world["published"] in await _opened(session, STRANGER)


@pytest.mark.parametrize("closing", ["archived_at", "deletion_started_at"])
async def test_closing_a_live_benchmark_alone_rewrites_the_members(
    session, closing
) -> None:
    """Archiving or deleting a published benchmark, with no other column changed,
    closes its members to the accounts with no grant, and undoing it opens them."""
    world = await _world(session)
    benchmark = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == world["published"]
        )
    )
    assert world["published"] in await _opened(session, STRANGER)

    for value, opens in ((datetime.now(UTC), False), (None, True)):
        await session.execute(
            sa.update(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id == benchmark)
            .values({closing: value})
        )
        await _agree(session)
        assert (world["published"] in await _opened(session, STRANGER)) is opens


async def test_joining_and_leaving_a_benchmark_rewrite_the_task(session) -> None:
    """A member row's insert and delete each rewrite its task, as does the delete of
    the benchmark that held it."""
    world = await _world(session)
    private = await session.get(Task, world["private"])
    granted = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == world["granted"]
        )
    )

    session.add(
        CustomBenchmarkTask(
            benchmark_id=granted,
            ordinal=7,
            task_id=private.task_id,
            task_digest=private.digest,
        )
    )
    await session.flush()
    await _agree(session)
    assert world["private"] in await _opened(session, GRANTEE)

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.task_id == world["private"]
        )
    )
    await _agree(session)
    assert world["private"] not in await _opened(session, GRANTEE)

    await session.execute(
        sa.delete(CustomBenchmark).where(CustomBenchmark.benchmark_id == granted)
    )
    await _agree(session)
    assert world["granted"] not in await _opened(session, GRANTEE)


async def test_replacing_a_benchmark_member_rewrites_both_tasks(session) -> None:
    """A member row moved to another task, as a fork update writes it, closes the old
    task to the benchmark's readers and opens the new one."""
    world = await _world(session)
    private = await session.get(Task, world["private"])

    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == world["granted"])
        .values(task_id=private.task_id, task_digest=private.digest)
    )
    await _agree(session)
    opened = await _opened(session, GRANTEE)
    assert world["private"] in opened
    assert world["granted"] not in opened


async def test_a_returned_fork_follows_its_parent_and_its_return(session) -> None:
    """A fork is every account's while its parent is curated: the parent's update and
    the return row's insert and delete each rewrite the fork."""
    world = await _world(session)
    fork, curated = [
        await session.get(Task, world[name]) for name in ("fork", "curated")
    ]

    await session.execute(
        sa.delete(TaskRunReturn).where(TaskRunReturn.fork_task_id == fork.task_id)
    )
    await _agree(session)
    assert fork.task_id not in await _opened(session, STRANGER)

    await _returned(session, fork, curated)
    await _agree(session)
    assert fork.task_id in await _opened(session, STRANGER)

    await session.execute(
        sa.update(Task)
        .where(Task.task_id == curated.task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )
    await _agree(session)
    assert fork.task_id not in await _opened(session, STRANGER)


async def test_a_benchmark_owner_who_is_not_the_author_opens_its_members(
    session,
) -> None:
    """The one account the keys open a task to that `visible_to` does not: a member's
    benchmark key is on its owner's list, which needs no grant row."""
    world = await _world(session)
    benchmark = await session.scalar(
        sa.select(CustomBenchmarkTask.benchmark_id).where(
            CustomBenchmarkTask.task_id == world["granted"]
        )
    )

    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark)
        .values(owner_id=STRANGER)
    )

    assert world["granted"] in await _opened(session, STRANGER)
    assert world["granted"] not in await _readable(session, STRANGER)
    assert world["unapproved"] not in await _opened(session, STRANGER)


async def test_a_deleted_task_leaves_no_key(session) -> None:
    """`task_keys` has no foreign key to cascade through, so the delete's own trigger
    drops the task's keys and leaves another task's alone."""
    await _accounts(session)
    gone, kept = await _task(session), await _task(session)
    await _share(session, gone)

    await session.execute(sa.delete(Task).where(Task.task_id == gone.task_id))

    assert await _keys(session, gone.task_id) == set()
    assert await _keys(session, kept.task_id) == {
        "audience:evidence",
        f"user:{AUTHOR}",
    }


async def test_the_backfill_writes_the_rows_the_triggers_kept(session) -> None:
    """The migration's own statement, run over tasks stored before it, gives the rows
    the triggers wrote one write at a time."""
    await _world(session)
    rows = sa.select(TaskKey.task_id, TaskKey.key)
    kept = set((await session.execute(rows)).tuples())

    await session.execute(sa.delete(TaskKey))
    await session.execute(sa.text(MIGRATION.BACKFILL))

    assert kept
    assert set((await session.execute(rows)).tuples()) == kept


async def test_the_catch_up_repairs_rows_a_write_changed_after_the_backfill(
    session,
) -> None:
    """Backfilled rows a later write made stale (a key lost, a key gained, a task
    deleted) become the rows the triggers kept once the catch-up runs."""
    world = await _world(session)
    rows = sa.select(TaskKey.task_id, TaskKey.key)
    kept = set((await session.execute(rows)).tuples())
    await session.execute(sa.delete(TaskKey).where(TaskKey.task_id == world["shared"]))
    session.add_all(
        [
            TaskKey(task_id=world["private"], key="audience:signed_in"),
            TaskKey(task_id=uuid4(), key="audience:evidence"),
        ]
    )
    await session.flush()
    assert set((await session.execute(rows)).tuples()) != kept

    await session.execute(sa.text(MIGRATION.CATCH_UP))

    assert set((await session.execute(rows)).tuples()) == kept


async def test_the_database_holds_the_functions_and_triggers_this_module_states(
    session,
) -> None:
    """The migrated database's function bodies and triggers are this module's own, so a
    change to either alone fails."""
    statements = stored.task_key_sql()
    bodies = {
        re.match(r"CREATE FUNCTION (\w+)\(", statement)[1]: statement.split("$$")[1]
        for statement in statements
        if statement.startswith("CREATE FUNCTION")
    }
    triggers = {
        re.match(r"CREATE TRIGGER (\w+) (\w+) (\w+) ON (\w+)", statement).groups()
        for statement in statements
        if statement.startswith("CREATE TRIGGER")
    }

    installed = await session.execute(
        sa.text("SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:names)"),
        {"names": list(bodies)},
    )
    fired = await session.execute(
        sa.text(
            "SELECT trigger_name, action_timing, event_manipulation,"
            " event_object_table FROM information_schema.triggers"
            " WHERE trigger_name LIKE 'task_keys_%'"
        )
    )

    assert len(bodies) + len(triggers) == len(statements)
    assert dict(installed.tuples().all()) == bodies
    assert set(fired.tuples().all()) == triggers
    assert {table for _name, _timing, _event, table in triggers} == {
        table for table, _tasks_named, _columns in stored.SOURCES
    }


async def test_a_share_granted_while_the_task_goes_private_leaves_no_key(
    isolated_engine,
) -> None:
    """A grant that waits on the task's row sees the visibility committed meanwhile, so
    a share granted while its task goes private writes no key for the account."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        task = await _task(setup, visibility=TaskVisibility.SHARED)
        await setup.commit()
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            await first.execute(
                sa.update(Task)
                .where(Task.task_id == task.task_id)
                .values(visibility=TaskVisibility.PRIVATE)
            )
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            second.add(
                TaskShare(task_id=task.task_id, user_id=SHAREE, granted_by=AUTHOR)
            )
            pending = asyncio.create_task(second.flush())
            await _wait_locked(observer, pid, pending)
            await first.commit()
            await asyncio.wait_for(pending, 5)
            await second.commit()

            keys = await _keys(observer, task.task_id)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()

    assert keys == {"audience:evidence", f"user:{AUTHOR}"}


async def test_two_appends_holding_a_task_shared_both_add_it_to_a_benchmark(
    isolated_engine,
) -> None:
    """Two appends that each hold the task `FOR SHARE`, as `_owned_versions` takes it,
    both finish: a refresh waits on the task's key row and never on the task's own."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        task = await _task(setup)
        boards = [await _benchmark(setup), await _benchmark(setup)]
        await setup.commit()
    held = sa.select(Task.task_id).where(Task.task_id == task.task_id)
    pending = None
    async with factory() as first, factory() as second, factory() as observer:
        try:
            await first.execute(held.with_for_update(read=True))
            await second.execute(held.with_for_update(read=True))
            await asyncio.wait_for(_join(first, boards[0], task), 5)
            pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(_join(second, boards[1], task))
            await _wait_locked(observer, pid, pending)
            await first.commit()
            await asyncio.wait_for(pending, 5)
            await second.commit()

            keys = await _keys(observer, task.task_id)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await second.rollback()
            await first.rollback()

    assert keys == {
        "audience:evidence",
        f"user:{AUTHOR}",
        *(f"bench:{board}" for board in boards),
    }


async def test_an_unpublish_finishes_while_a_draft_save_holds_a_member(
    isolated_engine,
) -> None:
    """An unpublish rewrites a member's keys while another request holds that task
    `FOR NO KEY UPDATE`, as a draft save does, so neither can wait on the other."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        task = await _task(setup)
        board = await _benchmark(setup, task, **PUBLIC)
        await setup.commit()
    held = sa.select(Task.task_id).where(Task.task_id == task.task_id)
    unpublish = (
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == board)
        .values(**UNPUBLISHED)
    )
    async with factory() as holder, factory() as writer:
        await holder.execute(held.with_for_update(key_share=True))
        await asyncio.wait_for(writer.execute(unpublish), 5)
        await writer.commit()
        keys = await _keys(writer, task.task_id)
        await holder.rollback()

    assert keys == {"audience:evidence", f"user:{AUTHOR}", f"bench:{board}"}


async def test_an_unpublish_and_a_visibility_change_of_its_member_both_finish(
    isolated_engine,
) -> None:
    """A visibility change holds its task `FOR UPDATE` (`_locked_task`) while an
    unpublish adds that member's keys, which waits on no task row, so both commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await _accounts(setup)
        task = await _task(setup)
        board = await _benchmark(setup, task, **PUBLIC)
        await setup.commit()
    held = sa.select(Task.task_id).where(Task.task_id == task.task_id)
    unpublish = (
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == board)
        .values(**UNPUBLISHED)
    )
    shared = (
        sa.update(Task)
        .where(Task.task_id == task.task_id)
        .values(visibility=TaskVisibility.SHARED)
    )
    pending = None
    async with factory() as holder, factory() as writer, factory() as observer:
        try:
            await holder.execute(held.with_for_update())
            await asyncio.wait_for(writer.execute(unpublish), 5)
            pid = await holder.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(holder.execute(shared))
            await _wait_locked(observer, pid, pending)
            await writer.commit()
            await asyncio.wait_for(pending, 5)
            await holder.commit()

            keys = await _keys(observer, task.task_id)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await holder.rollback()

    assert keys == {"audience:evidence", f"user:{AUTHOR}", f"bench:{board}"}
