"""Stored campaign keys: the rows the triggers keep, against `campaign_readable`."""

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from benchmark_facets_support import _membership
from benchmark_sharing_authoring_locks_support import _wait_locked
from dataset_reads_api_support import _member, _publication
from run_group_summary_support import _migration
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    Campaign,
    CampaignKey,
    CampaignKeyPending,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.services import campaign_keys as stored
from ge_api.services.visibility import campaign_readable
from ge_api.testing import seed_dev_users
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

STARTER = "dev-contributor"
#: Every account the `users` fixture stores, one of each role.
VIEWERS = ("dev-contributor", "dev-reviewer", "dev-lab", "dev-dev", "dev-admin")
SIGNED_IN = "audience:signed_in"
CURATED, LISTED, PRIVATE = (
    TaskVisibility.BENCHMARK,
    TaskVisibility.LISTED,
    TaskVisibility.PRIVATE,
)
#: A published benchmark's columns and an unpublished one's, as the routes write them.
PUBLIC = {"visibility": "public", "published_at": datetime(2026, 11, 1, tzinfo=UTC)}
UNPUBLISHED = {"visibility": "private", "published_at": None}
#: Every campaign the world below stores, by the name the tests use for it.
World = dict[str, UUID]
#: The campaigns of that world the rule serves as it is first stored.
LIVE = {"open", "ended", "accepted", "published"}
#: The revision that creates `campaign_keys`, for its own backfill statement.
MIGRATION = _migration(
    Path(__file__).parents[1] / "migrations/versions/20261130_campaign_keys.py"
)


async def _dataset(
    session: AsyncSession, seed: str, *members: TaskVisibility
) -> tuple[UUID, list[Task]]:
    """Store a publication whose member tasks hold *members*' visibilities, in order."""
    dataset_id = await _publication(
        session, name=f"keys-{seed}", seed=seed, task_count=len(members)
    )
    tasks = [
        await _member(session, dataset_id, ordinal=ordinal, seed=seed)
        for ordinal in range(len(members))
    ]
    # An insert lands a benchmark-reference task as `benchmark`, so each is set after
    # it; the database lists a task only once its review is accepted.
    for task, held in zip(tasks, members, strict=True):
        own = Task.task_id == task.task_id
        if held is LISTED:
            await _set(session, Task, own, state=ReviewState.ACCEPTED)
        await _set(session, Task, own, visibility=held)
    return dataset_id, tasks


async def _benchmark(session: AsyncSession, **fields: object) -> UUID:
    """Store a custom benchmark of the starter's, changed by *fields*."""
    benchmark = CustomBenchmark(
        owner_id=STARTER,
        name=f"Keys {uuid4()}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        **fields,
    )
    session.add(benchmark)
    await session.flush()
    return benchmark.benchmark_id


async def _campaign(
    session: AsyncSession, status: str = "open", **source: UUID
) -> UUID:
    """Store one campaign on the dataset or benchmark *source* names, on its own model
    so two open ones can share a benchmark."""
    campaign = Campaign(
        started_by=STARTER,
        status=status,
        setup={},
        task_total=2,
        harness="codex",
        harness_version="0.155.0",
        provider="openai",
        model=f"model-{uuid4().hex[:10]}",
        **source,
    )
    session.add(campaign)
    await session.flush()
    return campaign.campaign_id


async def _set(
    session: AsyncSession, row: type, where: object, **values: object
) -> None:
    """Write *values* to the rows of *row* that *where* matches, in one statement."""
    await session.execute(sa.update(row).where(where).values(**values))


async def _world(session: AsyncSession) -> World:
    """Store one campaign of every kind the rule tells apart."""
    public, _ = await _dataset(session, "pub", CURATED, CURATED)
    mixed, _ = await _dataset(session, "mix", CURATED, PRIVATE)
    accepted, _ = await _dataset(session, "acc", LISTED)
    now = datetime.now(UTC)
    return {
        "open": await _campaign(session, dataset_id=public),
        "starting": await _campaign(session, "starting", dataset_id=public),
        "ended": await _campaign(session, "ended", dataset_id=public),
        "hidden_member": await _campaign(session, dataset_id=mixed),
        "accepted": await _campaign(session, dataset_id=accepted),
        "published": await _campaign(
            session, custom_benchmark_id=await _benchmark(session, **PUBLIC)
        ),
        "unpublished": await _campaign(
            session, custom_benchmark_id=await _benchmark(session)
        ),
        "archived": await _campaign(
            session,
            custom_benchmark_id=await _benchmark(session, **PUBLIC, archived_at=now),
        ),
        "deleting": await _campaign(
            session,
            custom_benchmark_id=await _benchmark(
                session, **PUBLIC, deletion_started_at=now
            ),
        ),
    }


async def _settle(session: AsyncSession) -> None:
    """Run the key rewrite the transaction's commit would run: the suite's session is
    rolled back and never commits."""
    for mode in ("IMMEDIATE", "DEFERRED"):
        await session.execute(sa.text(f"SET CONSTRAINTS campaign_keys_settle {mode}"))


async def _opened(session: AsyncSession, user_id: str) -> set[UUID]:
    """The campaigns one of whose stored keys the account's stored list holds."""
    await _settle(session)
    held = await session.scalar(
        sa.select(User.permissions).where(User.user_id == user_id)
    )
    rows = await session.scalars(
        sa.select(CampaignKey.campaign_id).where(CampaignKey.key.in_(held)).distinct()
    )
    return set(rows)


async def _readable(session: AsyncSession) -> set[UUID]:
    """The campaigns the live rule serves, the same for every signed-in account."""
    return set(
        await session.scalars(
            sa.select(Campaign.campaign_id).where(campaign_readable())
        )
    )


async def _agree(session: AsyncSession, world: World) -> set[str]:
    """Every viewer's stored keys open exactly the campaigns the live rule serves;
    returns those campaigns' names."""
    readable = await _readable(session)
    for user_id in VIEWERS:
        assert await _opened(session, user_id) == readable, user_id
    return {name for name, campaign_id in world.items() if campaign_id in readable}


async def _keys(session: AsyncSession, campaign_id: UUID) -> set[str]:
    """The campaign's stored keys."""
    await _settle(session)
    return set(
        await session.scalars(
            sa.select(CampaignKey.key).where(CampaignKey.campaign_id == campaign_id)
        )
    )


async def test_stored_keys_open_each_campaign_to_the_accounts_the_rule_does(
    session, users
) -> None:
    """Every account opens the started campaigns whose members are all public or whose
    benchmark is published and live, and no other; each holds the signed-in key only."""
    world = await _world(session)

    assert await _agree(session, world) == LIVE
    for name in LIVE:
        assert await _keys(session, world[name]) == {SIGNED_IN}


async def test_a_deactivated_account_opens_no_campaign(session, users) -> None:
    """An account switched off holds no key, so no stored key opens a campaign to it."""
    await _world(session)

    await _set(session, User, User.user_id == STARTER, is_active=False)

    assert await _opened(session, STARTER) == set()


async def test_a_campaign_that_leaves_starting_takes_its_key(session, users) -> None:
    """A campaign holds no key while it starts and the signed-in key once it fills."""
    world = await _world(session)
    starting = Campaign.campaign_id == world["starting"]
    assert await _keys(session, world["starting"]) == set()

    await _set(session, Campaign, starting, status="filling")

    assert await _keys(session, world["starting"]) == {SIGNED_IN}
    assert await _agree(session, world) == LIVE | {"starting"}


async def test_a_counter_write_leaves_the_key_as_it_is(session, users) -> None:
    """A write to a column the rule does not read keeps a campaign's key and gives a
    closed one none."""
    world = await _world(session)

    await _set(session, Campaign, sa.true(), finished_count=1)

    assert await _agree(session, world) == LIVE


async def test_hiding_a_member_closes_its_campaigns_and_showing_it_opens_them(
    session, users
) -> None:
    """A member task that stops being public takes the key from every campaign on its
    benchmark, and the key returns when the task is public again."""
    world = await _world(session)
    member = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id)
        .join(Campaign, Campaign.dataset_id == CanonicalDatasetTask.dataset_id)
        .where(Campaign.campaign_id == world["open"])
        .limit(1)
    )

    await _set(session, Task, Task.task_id == member, visibility=PRIVATE)

    assert await _agree(session, world) == {"accepted", "published"}

    await _set(session, Task, Task.task_id == member, visibility=CURATED)

    assert await _agree(session, world) == LIVE


async def test_a_review_decision_on_a_listed_member_rewrites_its_campaign(
    session, users
) -> None:
    """A listed member opens its campaign only while it is accepted."""
    world = await _world(session)
    listed = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id)
        .join(Campaign, Campaign.dataset_id == CanonicalDatasetTask.dataset_id)
        .where(Campaign.campaign_id == world["accepted"])
    )

    await _set(session, Task, Task.task_id == listed, state=ReviewState.REJECTED)

    assert await _agree(session, world) == LIVE - {"accepted"}

    await _set(session, Task, Task.task_id == listed, state=ReviewState.ACCEPTED)

    assert await _agree(session, world) == LIVE


async def test_a_hidden_task_joining_and_leaving_a_benchmark_rewrites_its_campaigns(
    session, users
) -> None:
    """A private task pinned to a benchmark closes the campaigns on it, and they open
    again when its membership row goes."""
    world = await _world(session)
    dataset_id = await session.scalar(
        sa.select(Campaign.dataset_id).where(Campaign.campaign_id == world["open"])
    )

    _other, [private] = await _dataset(session, "join", PRIVATE)

    session.add(CanonicalDatasetTask(**_membership(dataset_id, 2, private)))
    await session.flush()

    assert await _agree(session, world) == {"accepted", "published"}

    await session.execute(
        sa.delete(CanonicalDatasetTask).where(
            CanonicalDatasetTask.dataset_id == dataset_id,
            CanonicalDatasetTask.ordinal == 2,
        )
    )

    assert await _agree(session, world) == LIVE


async def test_unpublishing_archiving_and_deleting_a_benchmark_close_its_campaign(
    session, users
) -> None:
    """A Community campaign holds its key only while its benchmark is published, not
    archived and not being deleted."""
    world = await _world(session)
    benchmark_id = await session.scalar(
        sa.select(Campaign.custom_benchmark_id).where(
            Campaign.campaign_id == world["published"]
        )
    )
    own = CustomBenchmark.benchmark_id == benchmark_id
    now = datetime.now(UTC)
    states = (UNPUBLISHED, {"archived_at": now}, {"deletion_started_at": now})

    for state in states:
        await _set(session, CustomBenchmark, own, **state)
        assert await _agree(session, world) == LIVE - {"published"}, state
        await _set(
            session,
            CustomBenchmark,
            own,
            **PUBLIC,
            archived_at=None,
            deletion_started_at=None,
        )
        assert await _agree(session, world) == LIVE, state


async def test_publishing_a_benchmark_opens_its_started_campaign(
    session, users
) -> None:
    """A campaign on an unpublished benchmark takes its key when the benchmark is
    published."""
    world = await _world(session)
    benchmark_id = await session.scalar(
        sa.select(Campaign.custom_benchmark_id).where(
            Campaign.campaign_id == world["unpublished"]
        )
    )

    await _set(
        session, CustomBenchmark, CustomBenchmark.benchmark_id == benchmark_id, **PUBLIC
    )

    assert await _agree(session, world) == LIVE | {"unpublished"}


async def test_a_campaign_deleted_with_its_benchmark_leaves_no_key(
    session, users
) -> None:
    """A campaign that goes with its publication or its custom benchmark takes its
    key rows with it, though no foreign key ties them."""
    await _world(session)
    dataset_ids = set(
        await session.scalars(
            sa.select(Campaign.dataset_id).where(Campaign.dataset_id.is_not(None))
        )
    )
    keyed = sa.select(sa.func.count()).select_from(CampaignKey)
    await _settle(session)
    assert await session.scalar(keyed) == 4
    session.expunge_all()

    await session.execute(sa.delete(CanonicalDatasetPublication))
    await session.execute(sa.delete(Dataset).where(Dataset.dataset_id.in_(dataset_ids)))
    await session.execute(sa.delete(CustomBenchmark))
    await _settle(session)

    assert await session.scalar(sa.select(sa.func.count()).select_from(Campaign)) == 0
    assert await session.scalar(keyed) == 0


async def test_the_backfill_writes_the_rows_the_triggers_kept(session, users) -> None:
    """The migration's own statement, run over campaigns stored before it, gives the
    rows the triggers wrote one write at a time."""
    await _world(session)
    rows = sa.select(CampaignKey.campaign_id, CampaignKey.key)
    await _settle(session)
    kept = set((await session.execute(rows)).tuples())

    await session.execute(sa.delete(CampaignKey))
    await session.execute(sa.text(MIGRATION.BACKFILL))

    assert kept
    assert set((await session.execute(rows)).tuples()) == kept


async def test_the_database_holds_the_functions_and_triggers_this_module_states(
    session,
) -> None:
    """The migrated database's function bodies and triggers are this module's own, so a
    change to either alone fails."""
    statements = stored.campaign_key_sql()
    bodies = {
        re.match(r"CREATE FUNCTION (\w+)\(", statement)[1]: statement.split("$$")[1]
        for statement in statements
        if statement.startswith("CREATE FUNCTION")
    }
    named = r"CREATE (?:CONSTRAINT )?TRIGGER (\w+)\s+(\w+) (\w+) ON (\w+)"
    triggers = {
        re.match(named, statement).groups()
        for statement in statements
        if not statement.startswith("CREATE FUNCTION")
    }

    installed = await session.execute(
        sa.text("SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:names)"),
        {"names": list(bodies)},
    )
    fired = await session.execute(
        sa.text(
            "SELECT trigger_name, action_timing, event_manipulation,"
            " event_object_table FROM information_schema.triggers"
            " WHERE trigger_name ~ '^campaign_(keys|sources)_'"
        )
    )

    assert len(bodies) + len(triggers) == len(statements)
    assert dict(installed.tuples().all()) == bodies
    assert set(fired.tuples().all()) == triggers
    assert {table for _name, _timing, _event, table in triggers} == {
        "campaign_key_pending",
        *(table for _kind, table, _queued, _columns in stored.SOURCES),
    }


async def _stored_campaign(isolated_engine, status: str) -> tuple[UUID, UUID]:
    """Commit a published benchmark and one campaign on it in *status*; returns the
    benchmark's id and the campaign's."""
    async with async_sessionmaker(isolated_engine)() as setup:
        await seed_dev_users(setup)
        benchmark_id = await _benchmark(setup, **PUBLIC)
        campaign_id = await _campaign(setup, status, custom_benchmark_id=benchmark_id)
        await setup.commit()
    return benchmark_id, campaign_id


async def _finish(pending: asyncio.Task | None, *sessions: AsyncSession) -> None:
    """Stop a statement still waiting and roll every session back."""
    if pending is not None and not pending.done():
        pending.cancel()
        with suppress(asyncio.CancelledError):
            await pending
    for session in sessions:
        await session.rollback()


async def test_a_write_to_a_campaigns_rule_holds_no_lock_another_writer_waits_on(
    isolated_engine,
) -> None:
    """An unpublish that has written its benchmark and an end that has written the
    campaign row meet on that row alone, as they did before keys were stored."""
    benchmark_id, campaign_id = await _stored_campaign(isolated_engine, "open")
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    own = Campaign.campaign_id == campaign_id
    pending = None
    async with factory() as closing, factory() as ending, factory() as observer:
        try:
            await _set(
                closing,
                CustomBenchmark,
                CustomBenchmark.benchmark_id == benchmark_id,
                **UNPUBLISHED,
            )
            # The end writes its row with the unpublish uncommitted, and does not wait.
            await asyncio.wait_for(_set(ending, Campaign, own, status="ended"), 5)
            pid = await closing.scalar(sa.text("SELECT pg_backend_pid()"))
            locked = sa.select(Campaign.campaign_id).where(own).with_for_update()
            pending = asyncio.create_task(closing.execute(locked))
            await _wait_locked(observer, pid, pending)
            await ending.commit()
            await asyncio.wait_for(pending, 5)
            await closing.commit()

            keys = await _keys(observer, campaign_id)
            left = await observer.scalar(
                sa.select(sa.func.count()).select_from(CampaignKeyPending)
            )
        finally:
            await _finish(pending, closing, ending)

    assert keys == set()
    assert left == 0


async def test_a_commit_waits_for_a_writer_that_settled_and_takes_its_key(
    isolated_engine,
) -> None:
    """An unpublish commits only after a start that already rewrote the campaign's key,
    so the key the start stored does not outlive the benchmark's closing."""
    benchmark_id, campaign_id = await _stored_campaign(isolated_engine, "starting")
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    pending = None
    async with factory() as starting, factory() as closing, factory() as observer:
        try:
            await _set(
                starting,
                Campaign,
                Campaign.campaign_id == campaign_id,
                status="filling",
            )
            # The start has rewritten the key and holds its lock, as inside its commit.
            await starting.execute(
                sa.text("SET CONSTRAINTS campaign_keys_settle IMMEDIATE")
            )
            own = CustomBenchmark.benchmark_id == benchmark_id
            await asyncio.wait_for(
                _set(closing, CustomBenchmark, own, **UNPUBLISHED), 5
            )
            pid = await closing.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(closing.commit())
            await _wait_locked(observer, pid, pending)
            await starting.commit()
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, starting, closing)

    assert keys == set()


async def _sources(isolated_engine) -> tuple[UUID, UUID, list[Task], Task]:
    """Commit a Library dataset of two shown members, a published benchmark and one
    hidden task of another dataset; returns the two ids, the members and that task."""
    async with async_sessionmaker(isolated_engine, expire_on_commit=False)() as setup:
        await seed_dev_users(setup)
        dataset_id, members = await _dataset(setup, "race", CURATED, CURATED)
        _, (hidden,) = await _dataset(setup, "side", PRIVATE)
        benchmark_id = await _benchmark(setup, **PUBLIC)
        # A committed member binds each app it names; these name none.
        await _set(setup, CanonicalDatasetTask, sa.true(), app_identities=[])
        await setup.commit()
    return dataset_id, benchmark_id, members, hidden


#: Every table whose write can close a campaign's rule from outside the campaign row.
CLOSERS = [
    table for kind, table, _id, _columns in stored.SOURCES if kind == stored.SOURCE
]
#: The one of them whose rows a start holds, so a start waits for a write to it.
HELD = "tasks"


def _closing(
    table: str, dataset_id: UUID, benchmark_id: UUID, members: list[Task], hidden: Task
) -> tuple[type, object, dict[str, object], dict[str, UUID]]:
    """The write to *table* that closes a campaign's rule, as a row, a filter and its
    values, with the source a campaign that reads it is started on."""
    first = sa.and_(
        CanonicalDatasetTask.dataset_id == dataset_id,
        CanonicalDatasetTask.ordinal == 0,
    )
    row, where, values = {
        "tasks": (Task, Task.task_id == members[0].task_id, {"visibility": PRIVATE}),
        "canonical_dataset_tasks": (
            CanonicalDatasetTask,
            first,
            {"task_id": hidden.task_id, "task_digest": hidden.digest},
        ),
        "custom_benchmarks": (
            CustomBenchmark,
            CustomBenchmark.benchmark_id == benchmark_id,
            UNPUBLISHED,
        ),
    }[table]
    source = (
        {"custom_benchmark_id": benchmark_id}
        if table == "custom_benchmarks"
        else {"dataset_id": dataset_id}
    )
    return row, where, values, source


@pytest.mark.parametrize("table", CLOSERS)
async def test_a_campaign_started_while_its_source_closes_holds_no_key(
    isolated_engine, table: str
) -> None:
    """A write that closes a campaign's rule before the campaign is stored leaves it no
    key: its commit finds the campaign and takes the key, or the start waits for it."""
    row, where, values, source = _closing(table, *await _sources(isolated_engine))
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    opened, pending = None, None
    async with factory() as closing, factory() as starting, factory() as observer:
        try:
            await _set(closing, row, where, **values)
            campaign_id = await asyncio.wait_for(
                _campaign(starting, "filling", **source), 5
            )
            pid = await starting.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(starting.commit())
            if table == HELD:
                await _wait_locked(observer, pid, pending)
            else:
                await asyncio.wait_for(pending, 5)
                opened = await _keys(observer, campaign_id)
                await observer.rollback()
            await asyncio.wait_for(closing.commit(), 5)
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, closing, starting)

    # A start that did not wait read its source as it was committed and took a key.
    assert opened == (None if table == HELD else {SIGNED_IN})
    assert keys == set()


@pytest.mark.parametrize("table", CLOSERS)
async def test_a_start_commits_after_a_closing_writer_that_settled_and_stores_no_key(
    isolated_engine, table: str
) -> None:
    """A start on a source that a settled writer closed commits only after that writer,
    so it reads the source closed and stores no key."""
    row, where, values, source = _closing(table, *await _sources(isolated_engine))
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    pending = None
    async with factory() as closing, factory() as starting, factory() as observer:
        try:
            await _set(closing, row, where, **values)
            # The write has found no campaign and holds its source, as in its commit.
            await closing.execute(
                sa.text("SET CONSTRAINTS campaign_keys_settle IMMEDIATE")
            )
            campaign_id = await asyncio.wait_for(
                _campaign(starting, "filling", **source), 5
            )
            pid = await starting.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(starting.commit())
            await _wait_locked(observer, pid, pending)
            await closing.commit()
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, closing, starting)

    assert keys == set()


async def test_a_start_waits_for_a_hide_that_settled_before_its_member_was_linked(
    isolated_engine,
) -> None:
    """A start on a dataset that linked a member after that member's hide settled
    commits only after the hide, so it reads the member hidden and stores no key."""
    _dataset_id, _benchmark_id, members, _hidden = await _sources(isolated_engine)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    member, pending = members[0], None
    async with (
        factory() as hiding,
        factory() as publishing,
        factory() as starting,
        factory() as observer,
    ):
        try:
            own = Task.task_id == member.task_id
            await _set(hiding, Task, own, visibility=PRIVATE)
            # The hide has resolved the member's datasets, as inside its commit.
            await hiding.execute(
                sa.text("SET CONSTRAINTS campaign_keys_settle IMMEDIATE")
            )
            later, _tasks = await _dataset(publishing, "later", CURATED)
            await _set(
                publishing,
                CanonicalDatasetTask,
                CanonicalDatasetTask.dataset_id == later,
                task_id=member.task_id,
                task_digest=member.digest,
                app_identities=[],
            )
            await asyncio.wait_for(publishing.commit(), 5)
            campaign_id = await asyncio.wait_for(
                _campaign(starting, "filling", dataset_id=later), 5
            )
            pid = await starting.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(starting.commit())
            await _wait_locked(observer, pid, pending)
            await hiding.commit()
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, hiding, publishing, starting)

    assert keys == set()


async def test_a_member_linked_to_a_campaigns_dataset_waits_for_its_settled_hide(
    isolated_engine,
) -> None:
    """A write that links a member to a dataset holding a campaign, after that member's
    hide settled, commits only after the hide and takes the campaign's key."""
    _dataset_id, _benchmark_id, members, _hidden = await _sources(isolated_engine)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    member, pending = members[0], None
    async with factory() as setup:
        later, _tasks = await _dataset(setup, "later", CURATED)
        own = CanonicalDatasetTask.dataset_id == later
        await _set(setup, CanonicalDatasetTask, own, app_identities=[])
        campaign_id = await _campaign(setup, "filling", dataset_id=later)
        await setup.commit()
    async with factory() as hiding, factory() as linking, factory() as observer:
        try:
            opened = await _keys(observer, campaign_id)
            await observer.rollback()
            shown = Task.task_id == member.task_id
            await _set(hiding, Task, shown, visibility=PRIVATE)
            # The hide has resolved the member's datasets, as inside its commit.
            await hiding.execute(
                sa.text("SET CONSTRAINTS campaign_keys_settle IMMEDIATE")
            )
            link = {"task_id": member.task_id, "task_digest": member.digest}
            await asyncio.wait_for(_set(linking, CanonicalDatasetTask, own, **link), 5)
            pid = await linking.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(linking.commit())
            await _wait_locked(observer, pid, pending)
            await hiding.commit()
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, hiding, linking)

    assert opened == {SIGNED_IN}
    assert keys == set()


async def test_a_rewrite_waits_for_a_campaigns_delete_and_stores_it_no_key(
    isolated_engine,
) -> None:
    """A write that would open a campaign commits only after a delete of that campaign
    that already settled, so the deleted campaign is left no key."""
    *_ids, hidden = await _sources(isolated_engine)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    member = CanonicalDatasetTask.task_id == hidden.task_id
    pending = None
    async with factory() as setup:
        dataset_id = await setup.scalar(
            sa.select(CanonicalDatasetTask.dataset_id).where(member)
        )
        campaign_id = await _campaign(setup, dataset_id=dataset_id)
        await setup.commit()
    async with factory() as deleting, factory() as showing, factory() as observer:
        try:
            own = Campaign.campaign_id == campaign_id
            await deleting.execute(sa.delete(Campaign).where(own))
            await deleting.execute(
                sa.text("SET CONSTRAINTS campaign_keys_settle IMMEDIATE")
            )
            shown = Task.task_id == hidden.task_id
            await asyncio.wait_for(_set(showing, Task, shown, visibility=CURATED), 5)
            pid = await showing.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(showing.commit())
            await _wait_locked(observer, pid, pending)
            await deleting.commit()
            await asyncio.wait_for(pending, 5)

            keys = await _keys(observer, campaign_id)
        finally:
            await _finish(pending, deleting, showing)

    assert keys == set()
