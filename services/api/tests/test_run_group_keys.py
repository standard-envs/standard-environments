"""Stored run group keys: an account's permission list opens exactly the groups the live
rules open, and every writer of a group keeps its keys current."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from custom_benchmark_rounds_api_support import (
    ADMIN,
    OWNER,
    STRANGER,
    _slot_revision,
)
from custom_benchmark_rounds_api_support import _benchmark as _custom_benchmark
from custom_benchmark_rounds_api_support import _group as _custom_group
from group_void_rerun_support import _shared_job, _slots
from run_group_summary_support import _asked
from run_groups_api_support import USER, _comparison, _versioned_codex_launch
from run_groups_api_support import _benchmark as _task_set
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_run_audience_keys import READER, _origin
from test_run_group_summaries import _launched

from ge_api.db.base import text_array
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    RunGroupJob,
    RunGroupKey,
    RunGroupSummaryAsk,
    RunGroupTask,
    Task,
    Trial,
    User,
)
from ge_api.db.tables.custom_benchmarks import (
    CustomBenchmark,
    CustomBenchmarkShare,
)
from ge_api.db.tables.tasks import GENERATED_ORIGIN_APPROVED
from ge_api.services import run_group_summaries as summaries
from ge_api.services.identity import read_principals
from ge_api.services.run_group_keys import store_group_keys
from ge_api.services.run_group_visibility import group_list_visibility
from ge_api.services.run_groups import evidence_readable_group_ids
from ge_api.services.worker_wakes import WorkerWakes
from ge_api.testing import (
    as_user,
    drain_group_asks,
    seed_dev_users,
    worker_sessions,
)
from ge_core.ports.runner import RunStatus

DEV = "dev-dev"
#: Each viewer and the cases their account lists; `_cases` builds every case.
OPENED = {
    OWNER: {
        "dataset",
        "dataset, owner only",
        "private",
        "shared",
        "shared, unapproved task",
        "shared, draft revision",
        "shared, owner only",
        "published",
        "published, unapproved task",
        "published, a stranger's run",
        "published then archived",
    },
    READER: {"shared", "published", "published, a stranger's run"},
    STRANGER: {"published", "published, a stranger's run"},
    ADMIN: {
        "dataset",
        "private",
        "shared",
        "shared, unapproved task",
        "shared, draft revision",
        "published",
        "published, unapproved task",
        "published, a stranger's run",
        "published then archived",
    },
}
OPENED[DEV] = OPENED[ADMIN]


async def _keys(session, group_id: UUID) -> set[str]:
    """The keys stored for one group."""
    await session.flush()
    return set(
        await session.scalars(
            sa.select(RunGroupKey.key).where(RunGroupKey.group_id == group_id)
        )
    )


async def _published(session, count: int = 1):
    """The owner's published benchmark over *count* tasks."""
    benchmark, tasks = await _custom_benchmark(session, count=count)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    await session.flush()
    return benchmark, tasks


async def _cases(client, session) -> dict[str, RunGroup]:
    """One group per access case, the owner's unless named: dataset, private, shared
    with the reader, and published benchmarks, each with its closing conditions."""
    source = await _task_set(session, count=2)
    dataset, _job = await _launched(client, session, "keys-dataset", source)
    hidden, _job = await _launched(client, session, "keys-dataset-hidden", source)
    cases = {
        "dataset": await session.get_one(RunGroup, dataset),
        "dataset, owner only": await session.get_one(RunGroup, hidden),
    }
    private, tasks = await _custom_benchmark(session, count=1)
    cases["private"] = await _custom_group(session, private, tasks)
    shared, tasks = await _custom_benchmark(session, count=2)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=shared.benchmark_id, user_id=READER, granted_by=OWNER
        )
    )
    await _origin(session, tasks[1], approved=False)
    cases["shared"] = await _custom_group(session, shared, tasks[:1])
    cases["shared, unapproved task"] = await _custom_group(session, shared, tasks[1:])
    cases["shared, draft revision"] = await _custom_group(session, shared, tasks[:1])
    await _slot_revision(session, cases["shared, draft revision"], tasks[0])
    cases["shared, owner only"] = await _custom_group(session, shared, tasks[:1])
    published, tasks = await _published(session, count=2)
    await _origin(session, tasks[1], approved=False)
    cases["published"] = await _custom_group(session, published, tasks[:1])
    cases["published, unapproved task"] = await _custom_group(
        session, published, tasks[1:]
    )
    cases["published, a stranger's run"] = await _custom_group(
        session, published, tasks[:1], submitted_by=STRANGER
    )
    archived, tasks = await _published(session)
    archived.archived_at = archived.updated_at = datetime.now(UTC)
    cases["published then archived"] = await _custom_group(session, archived, tasks)
    for name in ("dataset, owner only", "shared, owner only"):
        cases[name].owner_only = True
    await session.flush()
    await store_group_keys(session, [group.group_id for group in cases.values()])
    return cases


@pytest.mark.parametrize("viewer", sorted(OPENED))
async def test_a_stored_permission_list_opens_the_groups_the_live_rules_open(
    client, session, users, viewer
) -> None:
    """The match Zero makes, a stored group key in the account's stored list, names the
    groups `evidence_readable_group_ids` and `group_list_visibility` name."""
    cases = await _cases(client, session)
    names = {group.group_id: name for name, group in cases.items()}
    principal = (await read_principals(session, [viewer]))[viewer]
    held = await session.scalar(
        sa.select(User.permissions).where(User.user_id == viewer)
    )

    keyed = await session.scalars(
        sa.select(RunGroupKey.group_id)
        .where(RunGroupKey.key == sa.any_(text_array(held)))
        .distinct()
    )
    listed = await session.scalars(
        sa.select(RunGroup.group_id).where(
            RunGroup.group_id.in_(names), *group_list_visibility(principal)
        )
    )
    read = await evidence_readable_group_ids(session, cases.values(), principal)

    assert {names[group_id] for group_id in keyed if group_id in names} == OPENED[
        viewer
    ]
    assert {names[group_id] for group_id in listed} == OPENED[viewer]
    assert {names[group_id] for group_id in read} == OPENED[viewer]


async def _built(client, session) -> tuple[UUID, list[Task]]:
    """Leave the key table holding an earlier group's key, as after worker start;
    returns that group's task set for the caller's own launch."""
    source = await _task_set(session, count=2)
    first, _job = await _launched(client, session, "keys-built", source)
    session.add(RunGroupKey(group_id=first, key=f"user:{USER}"))
    await session.flush()
    return source


async def test_a_launch_stores_its_groups_keys_with_no_pass(
    client, session, users
) -> None:
    """A new group is listed from its launch commit: no pass has to key it first."""
    source = await _built(client, session)

    group_id, _job = await _launched(client, session, "keys-launch", source)

    assert await _keys(session, group_id) == {f"user:{USER}", "audience:evidence"}


async def test_a_launch_into_an_empty_key_table_leaves_its_group_for_the_pass(
    client, session, users
) -> None:
    """Before worker start has keyed every group, a launch stores no key, so no list
    holds that group alone; the pass its ask brings keys it."""
    group_id, _job = await _launched(client, session, "keys-unbuilt")

    assert await session.scalar(sa.select(sa.func.count(RunGroupKey.key))) == 0
    await drain_group_asks(session)
    assert await _keys(session, group_id) == {f"user:{USER}", "audience:evidence"}


async def _keys_locks(session) -> int:
    """How many keys locks (advisory class 1527) this transaction holds."""
    held = await session.scalar(
        sa.text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            " AND classid = 1527 AND pid = pg_backend_pid()"
        )
    )
    return int(held)


async def test_a_launch_keys_its_new_group_without_the_keys_lock(
    client, session, users
) -> None:
    """A launch's transaction goes on to its join and commit hooks holding no keys
    lock, which the write of an already stored group takes."""
    source = await _built(client, session)
    # The harness drains asks before each request, and that drain takes the keys lock.
    session.info["score_projector"] = False

    group_id, _job = await _launched(client, session, "keys-launch-lock", source)

    assert await _keys(session, group_id) and await _keys_locks(session) == 0
    await store_group_keys(session, [group_id])
    assert await _keys_locks(session) == 1


async def test_a_key_write_that_waited_on_the_lock_stores_what_was_committed_meanwhile(
    isolated_engine,
) -> None:
    """A key write waits behind the lock's holder and calculates after the wait, so a
    group turned owner-only meanwhile is stored without the operators' key."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup:
        await seed_dev_users(setup)
        benchmark, tasks = await _custom_benchmark(setup, count=1)
        group_id = (await _custom_group(setup, benchmark, tasks)).group_id
        await store_group_keys(setup, [group_id])
        await setup.commit()
    pending = None
    async with factory() as holder, factory() as writer, factory() as observer:
        try:
            assert "audience:evidence" in await _keys(observer, group_id)
            await observer.rollback()
            await holder.execute(sa.select(sa.func.pg_advisory_xact_lock(1527, 0)))
            await holder.execute(
                sa.update(RunGroup)
                .where(RunGroup.group_id == group_id)
                .values(owner_only=True)
            )
            pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
            pending = asyncio.create_task(store_group_keys(writer, [group_id]))
            await _wait_locked(observer, pid, pending)
            await holder.commit()
            await asyncio.wait_for(pending, 5)
            await writer.commit()

            keys = await _keys(observer, group_id)
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            await writer.rollback()
            await holder.rollback()

    assert keys == {f"user:{OWNER}"}


async def test_a_comparison_launch_stores_every_groups_keys(
    client, session, users
) -> None:
    """Each compared group is keyed in the launch commit, as a single launch's is."""
    await _published_group(session)
    request = await _versioned_codex_launch(client, session, None, enabled=True)
    body = _comparison(
        request,
        "keys-comparison",
        {"harness_versions": {"codex": "0.156.1"}},
        {"harness_versions": {"codex": "0.155.0"}},
    )

    created = await client.post(
        "/run-groups/comparisons", json=body, headers=as_user(USER)
    )

    assert created.status_code == 202, created.text
    groups = [UUID(group["group_id"]) for group in created.json()["groups"]]
    assert len(groups) == 2
    for group_id in groups:
        assert await _keys(session, group_id) == {f"user:{USER}", "audience:evidence"}


async def _published_group(session) -> tuple[RunGroup, set[str]]:
    """A drained group on a published benchmark with the keys it holds while open."""
    benchmark, tasks = await _published(session)
    group = await _custom_group(session, benchmark, tasks)
    await _shared_job(session, group, tasks[0], rewards=(0.99,), voids=0)
    await drain_group_asks(session)
    return group, {
        f"user:{OWNER}",
        "audience:evidence",
        f"bench:{benchmark.benchmark_id}",
        "bench:open",
    }


async def _own_credentials(session, group: RunGroup) -> set[str]:
    """Mark the group as run on private credentials; returns the keys it loses."""
    group.owner_only = True
    return {"audience:evidence", f"bench:{group.custom_benchmark_id}", "bench:open"}


async def _unpublish(session, group: RunGroup) -> set[str]:
    """Take the group's benchmark private again; returns the keys it loses."""
    benchmark = await session.get_one(CustomBenchmark, group.custom_benchmark_id)
    benchmark.visibility, benchmark.published_at = "private", None
    return {"bench:open"}


async def _archive(session, group: RunGroup) -> set[str]:
    """Archive the group's benchmark; returns the keys it loses."""
    benchmark = await session.get_one(CustomBenchmark, group.custom_benchmark_id)
    benchmark.archived_at = benchmark.updated_at = datetime.now(UTC)
    return {"bench:open"}


async def _start_deletion(session, group: RunGroup) -> set[str]:
    """Start the benchmark's deletion as its delete writes it; returns the keys lost."""
    benchmark = await session.get_one(CustomBenchmark, group.custom_benchmark_id)
    benchmark.deletion_started_at = datetime.now(UTC)
    return {"bench:open"}


async def _draft_slot(session, group: RunGroup) -> set[str]:
    """Record a draft revision in one of the group's slots; returns the keys lost."""
    task_id = await session.scalar(
        sa.select(RunGroupTask.task_id).where(RunGroupTask.group_id == group.group_id)
    )
    await _slot_revision(session, group, await session.get_one(Task, task_id))
    return {f"bench:{group.custom_benchmark_id}", "bench:open"}


@pytest.mark.parametrize(
    "narrow", [_own_credentials, _unpublish, _archive, _start_deletion, _draft_slot]
)
async def test_a_write_that_closes_a_group_asks_and_the_pass_drops_its_keys(
    session, users, narrow
) -> None:
    """Each write that takes a group out of a share's reach leaves an ask, and the pass
    that answers it removes exactly the keys that reached it."""
    group, held = await _published_group(session)
    assert await _keys(session, group.group_id) == held

    lost = await narrow(session, group)
    await session.flush()

    assert await _asked(session, group.group_id) >= 1
    await drain_group_asks(session)
    assert await _keys(session, group.group_id) == held - lost


async def test_approving_a_generated_task_moves_the_owners_key_to_the_shares(
    session, users
) -> None:
    """An unapproved group holds only the benchmark owner's key; approval asks, and the
    pass gives it the keys a recipient and a published benchmark's readers hold."""
    benchmark, tasks = await _published(session)
    await _origin(session, tasks[0], approved=False)
    group = await _custom_group(session, benchmark, tasks)
    await _shared_job(session, group, tasks[0], rewards=(0.99,), voids=0)
    await drain_group_asks(session)
    own = {f"user:{OWNER}", "audience:evidence"}
    assert await _keys(session, group.group_id) == {
        *own,
        f"bench_owner:{benchmark.benchmark_id}",
    }

    tasks[0].generated_origin = GENERATED_ORIGIN_APPROVED
    await session.flush()
    await drain_group_asks(session)

    assert await _keys(session, group.group_id) == {
        *own,
        f"bench:{benchmark.benchmark_id}",
        "bench:open",
    }


async def test_approving_a_generated_task_rekeys_a_group_that_has_no_trial_yet(
    session, users
) -> None:
    """A launch writes an execution for every group task, so approval asks for a queued
    group with no trial row, and the pass moves the owner's key to the shares."""
    benchmark, tasks = await _published(session)
    await _origin(session, tasks[0], approved=False)
    group = await _custom_group(session, benchmark, tasks)
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=OWNER,
        task_id=tasks[0].task_id,
        status=RunStatus.PENDING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id, task_id=tasks[0].task_id, job_id=job.job_id
        )
    )
    await _slots(session, group, tasks[0], job, 1)
    await drain_group_asks(session)
    own = {f"user:{OWNER}", "audience:evidence"}
    assert await _keys(session, group.group_id) == {
        *own,
        f"bench_owner:{benchmark.benchmark_id}",
    }
    assert await session.scalar(sa.select(sa.func.count(Trial.trial_id))) == 0

    tasks[0].generated_origin = GENERATED_ORIGIN_APPROVED
    await session.flush()

    assert await _asked(session, group.group_id) >= 1
    await drain_group_asks(session)
    assert await _keys(session, group.group_id) == {
        *own,
        f"bench:{benchmark.benchmark_id}",
        "bench:open",
    }


async def test_a_pass_that_moves_no_key_rewrites_no_key_row(session, users) -> None:
    """Keys are written by difference, so an unchanged group sends Zero no row."""
    group, _held = await _published_group(session)
    versions = sa.text(
        "SELECT key, ctid::text, xmin::text FROM run_group_keys WHERE group_id = :g"
    )
    before = (await session.execute(versions, {"g": group.group_id})).all()

    await store_group_keys(session, [group.group_id])

    after = (await session.execute(versions, {"g": group.group_id})).all()
    assert sorted(after) == sorted(before) and len(before) == 4


async def test_a_group_whose_summary_fails_still_has_its_keys_rewritten(
    session, users, monkeypatch
) -> None:
    """Keys are calculated apart from the summary, so a pass that cannot recalculate a
    closed group still takes its share keys away, and reports the failure."""
    group, held = await _published_group(session)
    lost = await _own_credentials(session, group)
    await session.flush()

    async def broken(_session, _group_id) -> bool:
        """A summary recalculation that fails."""
        raise RuntimeError("summary unavailable")

    monkeypatch.setattr(summaries, "refresh_group", broken)

    assert await summaries.drain_asks(worker_sessions(session)) == (True, True)

    assert await _keys(session, group.group_id) == held - lost
    assert await _asked(session, group.group_id) >= 1


def _wakes(monkeypatch, *, listening: bool) -> WorkerWakes:
    """Give the pass its own wake registry, its listener subscribed or down."""
    registry = WorkerWakes()
    if listening:
        registry.resync()
    monkeypatch.setattr(summaries, "worker_wakes", registry)
    return registry


@pytest.fixture(params=[False, True], ids=["listener-down", "listening"])
def wakes(request, monkeypatch) -> WorkerWakes:
    """The pass's wake registry, under each state of its listener."""
    return _wakes(monkeypatch, listening=request.param)


async def test_a_failed_key_write_leaves_its_asks_for_the_next_key_write(
    session, users, monkeypatch, wakes
) -> None:
    """A key write that fails reads no ask: the pass reports it and keeps the asks, and
    the next key write, in that pass or a later one, takes the share keys away."""
    group, held = await _published_group(session)
    lost = await _own_credentials(session, group)
    await session.flush()
    store = summaries.store_group_keys
    failures = {"left": -1}

    async def broken(_session, _group_id) -> bool:
        """A summary recalculation that fails, so only the key pass keys the group."""
        raise RuntimeError("summary unavailable")

    async def flaky(worker, group_ids) -> set[UUID]:
        """A key write that fails while failures are left; below zero, every time."""
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("keys unavailable")
        return await store(worker, group_ids)

    monkeypatch.setattr(summaries, "refresh_group", broken)
    monkeypatch.setattr(summaries, "store_group_keys", flaky)

    assert await summaries.drain_asks(worker_sessions(session)) == (True, True)
    assert await _keys(session, group.group_id) == held
    assert await _asked(session, group.group_id) >= 1

    # Only the pass's first key write fails; the one after the group must still see it.
    failures["left"] = 1
    assert await summaries.drain_asks(worker_sessions(session)) == (True, True)
    assert await _keys(session, group.group_id) == held - lost
    assert await _asked(session, group.group_id) >= 1


async def test_a_pass_no_ask_joins_reads_the_asks_once(
    client, session, users, monkeypatch
) -> None:
    """With its listener up and no wake, a pass reads the asks before its first group
    and not again, however many groups it recalculates."""
    _wakes(monkeypatch, listening=True)
    source = await _task_set(session, count=2)
    first, _job = await _launched(client, session, "keys-once-first", source)
    second, _job = await _launched(client, session, "keys-once-second", source)
    await drain_group_asks(session)
    session.add_all(
        [RunGroupSummaryAsk(group_id=first), RunGroupSummaryAsk(group_id=second)]
    )
    await session.flush()
    reads: list[int] = []
    key_asked = summaries._key_asked

    async def counted(factory, read) -> bool:
        """Note each read of the asks."""
        reads.append(len(read))
        return await key_asked(factory, read)

    monkeypatch.setattr(summaries, "_key_asked", counted)

    assert await summaries.drain_asks(worker_sessions(session)) == (True, False)

    assert len(reads) == 1


async def test_a_group_closed_during_a_pass_is_keyed_before_the_next_summary(
    client, session, users, monkeypatch, wakes
) -> None:
    """An ask committed while one group recalculates, its wake delivered, has its keys
    written in the next commit; its summary waits for the next pass, its ask kept."""
    factory = worker_sessions(session)
    group, held = await _published_group(session)
    source = await _task_set(session, count=2)
    first, _job = await _launched(client, session, "keys-late-first", source)
    second, _job = await _launched(client, session, "keys-late-second", source)
    await drain_group_asks(session)
    session.add_all(
        [RunGroupSummaryAsk(group_id=first), RunGroupSummaryAsk(group_id=second)]
    )
    await session.flush()
    seen: list[set[str]] = []
    refresh = summaries.refresh_group

    async def recorded(worker, group_id) -> bool:
        """Close the published group during the first recalculation, and note the keys
        it holds when the second starts."""
        if seen:
            seen.append(await _keys(worker, group.group_id))
        else:
            seen.append(set())
            async with factory() as writer, writer.begin():
                await writer.execute(
                    sa.update(RunGroup)
                    .where(RunGroup.group_id == group.group_id)
                    .values(owner_only=True)
                )
            # The ask's insert trigger notifies on commit; only a listener that is up
            # hears it, and a pass whose listener is down reads the asks regardless.
            if wakes.available:
                wakes.receive(None, 0, "ge_live_changes", summaries.SUMMARY_SUBJECT)
        return await refresh(worker, group_id)

    monkeypatch.setattr(summaries, "refresh_group", recorded)

    assert await summaries.drain_asks(factory) == (True, False)

    lost = {"audience:evidence", f"bench:{group.custom_benchmark_id}", "bench:open"}
    assert seen == [set(), held - lost]
    assert await _asked(session, group.group_id) >= 1


async def test_worker_start_makes_every_groups_keys_the_calculated_ones(
    client, session, users
) -> None:
    """Worker start keys a group never keyed and drops a key an older worker's pass
    left behind, asking for neither: their summaries are current."""
    source = await _task_set(session, count=2)
    unkeyed, _job = await _launched(client, session, "keys-start-unkeyed", source)
    stale, _job = await _launched(client, session, "keys-start-stale", source)
    await drain_group_asks(session)
    await session.execute(sa.delete(RunGroupKey).where(RunGroupKey.group_id == unkeyed))
    await session.execute(
        sa.insert(RunGroupKey).values(group_id=stale, key="bench:open")
    )

    await summaries.ask_for_stale_rows(worker_sessions(session))

    for group_id in (unkeyed, stale):
        assert await _keys(session, group_id) == {f"user:{USER}", "audience:evidence"}
        assert await _asked(session, group_id) == 0
