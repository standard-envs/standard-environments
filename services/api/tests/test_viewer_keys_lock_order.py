"""A new-benchmark fork and the run-list pass each take the run-list lock before any
`vk:` lock, and a publish takes it only once its members' families are projected."""

from __future__ import annotations

import asyncio
import statistics
import time
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_delete_push_lock_order import SetupStop, _backend, _some_lock_waits
from test_campaign_follow_asks import _committed
from test_custom_benchmark_rounds_api import ADMIN, OWNER, _benchmark, _group, _trial
from test_forks_api import NEW_BENCHMARK, _parent
from test_run_withheld import _public_run
from test_transaction_lock_order import _deadlocks
from test_viewer_keys import _rows, _rule

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import CustomBenchmark, RunListAsk, RunListHold, RunListKey, Task
from ge_api.services import forks, run_list_rows, score_drain, score_projection
from ge_api.services.run_list_rows import drain_run_asks
from ge_api.services.run_visibility import RUN_LIST_LOCK, store_viewer_keys
from ge_api.services.visibility import set_visibility
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _held_run(
    factory, engine, bundle_storage, tmp_path, parents: int = 1
) -> tuple[UUID, list[UUID]]:
    """A stored run whose task then goes private, leaving a hold and an ask for the
    pass, and *parents* accepted parents to fork; returns the run's and their ids."""
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    async with engine.connect() as connection:
        # Bound as the suite session is, so `_public_run`'s pass sees its rows; the
        # session's commit releases its savepoint and the connection's commits it.
        transaction = await connection.begin()
        seeds = async_sessionmaker(
            bind=connection,
            expire_on_commit=False,
            autoflush=SESSION_AUTOFLUSH,
            join_transaction_mode="create_savepoint",
        )
        async with seeds() as seed:
            job, _trial, task = await _public_run(seed)
            ids = (job.job_id, task.task_id)
            labels = ["barrier"] + [f"barrier-{n}" for n in range(1, parents)]
            parent_ids = [
                (await _parent(seed, bundle_storage, tmp_path, label)).task_id
                for label in labels
            ]
            await seed.commit()
        await transaction.commit()
    async with factory() as seed:
        # The sign-in writes for `_committed`'s accounts, which it inserts rowless.
        await store_viewer_keys(seed)
        await seed.commit()
    async with factory() as seed:
        member = await seed.get(Task, ids[1])
        assert member is not None
        await set_visibility(seed, member, owner, TaskVisibility.PRIVATE)
        await seed.commit()
    async with factory() as check:
        held = await check.scalar(
            sa.select(sa.func.count())
            .select_from(RunListHold)
            .where(RunListHold.job_id == ids[0])
        )
    if not held:
        raise SetupStop("the private task held no run for the pass")
    return ids[0], parent_ids


def _pause(monkeypatch) -> tuple[asyncio.Event, asyncio.Event, list[int]]:
    """Hold the fork just after `create_custom_benchmark` wrote the new benchmark's
    keys; the list gets the fork's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    create = forks.create_custom_benchmark

    async def created(session, *args, **named):
        """Pause holding the locks the create path's key write took, before any task
        is forked."""
        benchmark = await create(session, *args, **named)
        holder.append(await _backend(session))
        reached.set()
        await release.wait()
        return benchmark

    monkeypatch.setattr(forks, "create_custom_benchmark", created)
    return reached, release, holder


async def _vk_locks(observer, holder: int) -> int:
    """Count the one-key advisory locks (the `vk:` locks) granted in this database to
    any backend but *holder*."""
    found = await observer.scalar(
        sa.text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            " AND objsubid = 1 AND granted AND pid <> :holder AND database ="
            " (SELECT oid FROM pg_database WHERE datname = current_database())"
        ).bindparams(holder=holder)
    )
    await observer.rollback()
    return int(found or 0)


async def _count(session, table, job_id: UUID) -> int:
    """How many of *table*'s rows name *job_id*."""
    return int(
        await session.scalar(
            sa.select(sa.func.count()).select_from(table).where(table.job_id == job_id)
        )
        or 0
    )


async def test_a_new_benchmark_fork_and_the_pass_take_the_run_list_lock_first(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """The pass waits on the fork's backend holding no `vk:` lock, the fork's state
    flush retakes the run-list lock, and both commit with no 40P01."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    job_id, (parent_id,) = await _held_run(
        factory, isolated_engine, bundle_storage, tmp_path
    )
    reached, release, holder = _pause(monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    tasks: list[asyncio.Task] = []
    forked: httpx.Response | None = None
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                fork = http.post(
                    "/forks",
                    json={"task_ids": [str(parent_id)], "new_benchmark": NEW_BENCHMARK},
                    headers=as_user(OWNER),
                )
                tasks.append(asyncio.create_task(fork))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the fork never reached its pause") from exc
                tasks.append(asyncio.create_task(drain_run_asks(factory)))
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0])
                    pass_vk_locks = await _vk_locks(observer, holder[0])
                release.set()
                forked, _drained = await asyncio.wait_for(asyncio.gather(*tasks), 30)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    if deadlocks:
        status = forked.status_code if forked is not None else None
        pytest.fail(
            f"RED-WITNESS 40P01={len(deadlocks)} fork={status} "
            f"pass_vk_locks={pass_vk_locks}"
        )
    assert forked is not None and forked.status_code == 201, forked and forked.text
    assert pass_vk_locks == 0
    async with factory() as check:
        assert await _count(check, RunListHold, job_id) == 0
        assert await _count(check, RunListAsk, job_id) == 0
        assert await _count(check, RunListKey, job_id) > 0
        made = UUID(forked.json()["benchmark"]["benchmark_id"])
        assert await check.get(CustomBenchmark, made) is not None
        for viewer in (OWNER, ADMIN):
            assert await _rows(check, viewer) == await _rule(check, viewer), viewer


#: How many forks run at once: 030045Z condition 3, Dave's rule that 50 must all land.
FORKS = 50


def _pause_pass(monkeypatch) -> tuple[asyncio.Event, asyncio.Event, list[int]]:
    """Hold the pass just after `_answer` took the run-list lock, before it stores a
    row; the list gets the pass's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    store = run_list_rows.store_with_floors

    async def paused(session, *args, **named):
        """Wait holding the run-list lock, then store the rows as the pass would."""
        holder.append(await _backend(session))
        reached.set()
        await release.wait()
        return await store(session, *args, **named)

    monkeypatch.setattr(run_list_rows, "store_with_floors", paused)
    return reached, release, holder


async def _lock_waits(observer, holder: int) -> tuple[int, int, int]:
    """The backends in this database waiting on any lock, those waiting on *holder*,
    and all backends connected to it."""
    found = await observer.execute(
        sa.text(
            "SELECT count(*) FILTER (WHERE wait_event_type = 'Lock'),"
            " count(*) FILTER (WHERE :holder = ANY(pg_blocking_pids(pid))), count(*)"
            " FROM pg_stat_activity WHERE datname = current_database()"
        ).bindparams(holder=holder)
    )
    waiting, on_holder, connected = found.one()
    await observer.rollback()
    return int(waiting), int(on_holder), int(connected)


async def _waiters(observer) -> list[str]:
    """One line per lock a backend in this database waits on: its type, mode, target
    (relation, advisory class/object, or transaction id) and the pids it waits on."""
    found = await observer.execute(
        sa.text(
            "SELECT l.pid, l.locktype, l.mode, CASE"
            " WHEN l.locktype = 'tuple'"
            "  THEN concat(l.relation::regclass, ' ', l.page, ':', l.tuple)"
            " WHEN l.relation IS NOT NULL THEN l.relation::regclass::text"
            " WHEN l.locktype = 'advisory'"
            "  THEN concat(l.classid, '/', l.objid, '/', l.objsubid)"
            " WHEN l.locktype = 'transactionid' THEN l.transactionid::text"
            " ELSE concat_ws('/', l.classid, l.objid, l.objsubid, l.virtualxid) END,"
            " pg_blocking_pids(l.pid)"
            " FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid"
            " WHERE NOT l.granted AND a.datname = current_database() ORDER BY l.pid"
        )
    )
    lines = [
        f"WAITER pid={pid} locktype={kind} mode={mode} target={target} waits_on={on}"
        for pid, kind, mode, target, on in found.all()
    ]
    await observer.rollback()
    return lines


async def test_fifty_new_benchmark_forks_against_a_held_pass_all_commit(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch
):
    """Fifty forks of distinct parents into new benchmarks, sent at once, all wait on a
    lock while the pass holds the run-list lock; then all commit with no 40P01."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    # Distinct parents: forks of one parent pick one fork name before any lock and
    # 49 get 409, a race older than this change (board row fork-name-race).
    job_id, parent_ids = await _held_run(
        factory, isolated_engine, bundle_storage, tmp_path, parents=FORKS
    )
    reached, release, holder = _pause_pass(monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    tasks: list[asyncio.Task] = []
    forked: list[httpx.Response] = []
    took: list[float] = []
    waits = (0, 0, 0)
    waiters: list[str] = []

    async def fork(http, index: int) -> httpx.Response:
        """One fork of parent *index* into its own new benchmark, timed from send to
        response."""
        started = time.perf_counter()
        name = f"{NEW_BENCHMARK['name']} {index}"
        response = await http.post(
            "/forks",
            json={
                "task_ids": [str(parent_ids[index])],
                "new_benchmark": {**NEW_BENCHMARK, "name": name},
            },
            headers=as_user(OWNER),
        )
        took.append((time.perf_counter() - started) * 1000)
        return response

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                tasks.append(asyncio.create_task(drain_run_asks(factory)))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    raise SetupStop("the pass never reached its pause") from exc
                tasks += [asyncio.create_task(fork(http, i)) for i in range(FORKS)]
                async with factory() as observer:
                    await _some_lock_waits(observer, tasks[1], holder[0], FORKS)
                    waits = await _lock_waits(observer, holder[0])
                    waiters = await _waiters(observer)
                release.set()
                done = await asyncio.wait_for(asyncio.gather(*tasks), 120)
                forked = list(done[1:])
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    statuses = sorted({response.status_code for response in forked})
    refused = [f"{r.status_code} {r.text}" for r in forked if r.status_code != 201]
    print(f"WAITERS pass_pid={holder[0]} count={len(waiters)}", *waiters, sep="\n")
    if deadlocks:
        pytest.fail(
            f"RED-WITNESS 40P01={len(deadlocks)} forks={len(forked)} "
            f"statuses={statuses} lock_waits={waits[0]} on_pass={waits[1]} "
            f"refused={refused}"
        )
    print(
        f"FIFTY-FORKS lock_waits={waits[0]} on_pass={waits[1]} connected={waits[2]} "
        f"fork_ms_p50={statistics.median(took):.1f} fork_ms_max={max(took):.1f}"
    )
    assert [response.status_code for response in forked] == [201] * FORKS, refused
    async with factory() as check:
        assert await _count(check, RunListHold, job_id) == 0
        assert await _count(check, RunListAsk, job_id) == 0
        assert await _count(check, RunListKey, job_id) > 0
        made = {UUID(r.json()["benchmark"]["benchmark_id"]) for r in forked}
        stored = await check.scalar(
            sa.select(sa.func.count())
            .select_from(CustomBenchmark)
            .where(CustomBenchmark.benchmark_id.in_(made))
        )
        assert len(made) == stored == FORKS
        for viewer in (OWNER, ADMIN):
            assert await _rows(check, viewer) == await _rule(check, viewer), viewer


async def _scored_benchmark(factory, members: int) -> UUID:
    """A committed private benchmark of *members* members, each its own family with a
    graded trial, so its publish has that many families to project."""
    async with factory() as seed:
        benchmark, tasks = await _benchmark(seed, members)
        group = await _group(seed, benchmark, tasks)
        for task in tasks:
            await _trial(seed, group, task)
        await seed.commit()
    return benchmark.benchmark_id


def _pause_projection(monkeypatch) -> tuple[asyncio.Event, asyncio.Event, list[int]]:
    """Hold the first family projection, the publish's, before it writes; later ones run
    at once; the list gets the publish's backend pid."""
    reached, release = asyncio.Event(), asyncio.Event()
    holder: list[int] = []
    project = score_projection.project_family

    async def paused(session, *args, **named):
        """Wait in the first projection only, then project as the drain would."""
        if not holder:
            holder.append(await _backend(session))
            reached.set()
            await release.wait()
        return await project(session, *args, **named)

    monkeypatch.setattr(score_projection, "project_family", paused)
    return reached, release, holder


async def _holds_run_list_lock(observer, backend: int) -> bool:
    """Whether *backend* holds the run-list lock, `pg_advisory_xact_lock(1526, 0)`."""
    found = await observer.scalar(
        sa.text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"
            " AND classid = :lock AND objid = 0 AND objsubid = 2 AND pid = :backend"
        ).bindparams(lock=RUN_LIST_LOCK, backend=backend)
    )
    await observer.rollback()
    return bool(found)


async def _start_nothing() -> None:
    """Stands in for the API's score drain starter without starting a drain."""


@pytest.mark.parametrize(
    ("members", "drain"),
    [(2, False), (1, True)],
    ids=["two-families", "one-family-drain-starter"],
)
async def test_a_fork_commits_while_a_publish_projects_its_members(
    api_app, isolated_engine, bundle_storage, tmp_path, monkeypatch, members, drain
):
    """A publish projects its members' families before it takes the run-list lock, so a
    fork sent during that projection commits before the publish does."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    _job_id, (parent_id,) = await _held_run(
        factory, isolated_engine, bundle_storage, tmp_path
    )
    benchmark_id = await _scored_benchmark(factory, members)
    if drain:
        # The API names a starter, so only a one-family publish projects in its request.
        monkeypatch.setattr(score_drain, "_starter", _start_nothing)
    reached, release, holder = _pause_projection(monkeypatch)
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    tasks: list[asyncio.Task] = []
    published: httpx.Response | None = None
    forked: httpx.Response | None = None
    holds: bool | None = None
    early = False
    waiters: list[str] = []
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http:
        with _deadlocks(isolated_engine) as deadlocks:
            try:
                publish = http.post(
                    f"/custom-benchmarks/{benchmark_id}/publish", headers=as_user(ADMIN)
                )
                tasks.append(asyncio.create_task(publish))
                try:
                    await asyncio.wait_for(reached.wait(), 20)
                except TimeoutError as exc:
                    said = tasks[0].done() and tasks[0].result().text
                    raise SetupStop(f"the publish never projected: {said}") from exc
                async with factory() as observer:
                    holds = await _holds_run_list_lock(observer, holder[0])
                fork = http.post(
                    "/forks",
                    json={"task_ids": [str(parent_id)], "new_benchmark": NEW_BENCHMARK},
                    headers=as_user(OWNER),
                )
                tasks.append(asyncio.create_task(fork))
                done, _pending = await asyncio.wait({tasks[1]}, timeout=30)
                early = bool(done)
                if not early:
                    async with factory() as observer:
                        waiters = await _waiters(observer)
                release.set()
                published, forked = await asyncio.wait_for(asyncio.gather(*tasks), 120)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    status = forked.status_code if forked is not None else None
    if not early:
        pytest.fail(
            f"RED-WITNESS the fork waited on the publish's projection: "
            f"publish_holds_run_list_lock={holds} fork={status} members={members} "
            f"drain_starter={drain} waiters={waiters}"
        )
    print(
        f"PUBLISH-FORK members={members} drain_starter={drain} "
        f"publish_holds_run_list_lock={holds} fork_first=True"
    )
    assert holds is False
    assert forked is not None and forked.status_code == 201, forked and forked.text
    assert published is not None and published.status_code == 200, (
        published and published.text
    )
    assert not deadlocks
    async with factory() as check:
        stored = await check.get(CustomBenchmark, benchmark_id)
        assert stored is not None and stored.visibility == "public"
