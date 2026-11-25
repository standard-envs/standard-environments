"""Members added to a published custom benchmark after its campaign started: each live
campaign gets them as its last open tiles, and migration 7d41c0e9a5b3's backfill."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_cells import _land, _trial
from test_campaign_outside_scores import _outside
from test_campaigns_api import ADMIN, _cells, _other_run, _range
from test_campaigns_custom_api import (
    _community,
    _push_fix,
    _seed_committed,
    _start,
)
from test_round_completion_api import OTHER

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    Task,
)
from ge_api.deps import get_session
from ge_api.services import campaign_cells
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.services.custom_benchmarks import _append_members, _mark_member_boards
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.runner import RunStatus


async def test_a_member_added_mid_campaign_becomes_its_last_open_tile(
    client, session, users, fake_catalogs
) -> None:
    """2026-11-25: RandomBench's added tasks never reached its open campaigns. An added
    member is appended as an open tile and a join runs it; a reorder adds no tile."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )
    assert appended.status_code == 200, appended.text
    reordered = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in reversed(tasks)],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert reordered.status_code == 200, reordered.text

    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id) for c in cells] == list(enumerate(tasks))
    assert [c.state for c in cells] == ["claimed"] * 2 + ["open"] * 5
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None and campaign.task_total == 7
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 6, 6, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert (joined.json()["claimed"], joined.json()["last_ordinal"]) == (1, 6)


async def test_the_backfill_appends_a_member_its_live_campaign_was_never_given(
    client, session, users, fake_catalogs
) -> None:
    """2026-11-25: six live RandomBench campaigns lacked the members added after they
    started. The migration appends each one once; a second run adds nothing."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    await session.execute(
        sa.delete(CustomBenchmarkTask).where(CustomBenchmarkTask.task_id == tasks[6])
    )
    await session.commit()
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None
    # Written as a member was before the follow existed: no campaign tile.
    session.add(
        CustomBenchmarkTask(
            benchmark_id=UUID(benchmark_id),
            ordinal=6,
            task_id=added.task_id,
            task_digest=added.digest,
        )
    )
    await session.commit()

    for _ in range(2):
        await _backfill(session)
        await session.commit()

    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id, c.state) for c in cells][5:] == [
        (5, tasks[5], "open"),
        (6, tasks[6], "open"),
    ]
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None and campaign.task_total == 7


async def test_an_add_reaches_every_live_campaign_after_its_own_last_tile(
    client, session, users, fake_catalogs
) -> None:
    """Two live setups with different tile counts each take the added member after
    their own last ordinal, and each total grows by one."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    older = await _start(client, benchmark_id, run)
    # A removed member's tile stays: the older campaign keeps six, the newer pins five.
    removed = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:5]],
            "expected_task_ids": [str(task_id) for task_id in tasks[:6]],
        },
        headers=as_user(ADMIN),
    )
    assert removed.status_code == 200, removed.text
    newer = await client.post(
        "/campaigns",
        json=_range(
            {**run, "harness_versions": {"codex": "0.155.0"}},
            0,
            1,
            "second",
            custom_benchmark_id=benchmark_id,
        ),
        headers=as_user(USER),
    )
    assert newer.status_code == 202, newer.text
    added = await session.get(Task, tasks[6])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    for started, tiles in ((older, 7), (newer.json(), 6)):
        cells = await _cells(session, started["campaign_id"])
        assert [(c.ordinal, c.task_id) for c in cells][-1] == (tiles - 1, tasks[6])
        assert len(cells) == tiles
        campaign = await session.get(Campaign, UUID(started["campaign_id"]))
        assert campaign is not None
        await session.refresh(campaign)
        assert campaign.task_total == tiles


async def test_an_add_whose_follow_ran_scans_the_live_campaigns_once(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """An add whose follow appended scans the live campaigns once: the fallback runs
    only when the follow failed."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None
    scans: list[int] = []
    real = campaign_cells.follow_added_members

    async def counted(session, campaign_ids) -> None:
        """Record each scan of the live campaigns, then run it."""
        scans.append(len(campaign_ids))
        await real(session, campaign_ids)

    monkeypatch.setattr(campaign_cells, "follow_added_members", counted)

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert scans == [1]
    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id) for c in cells][-1] == (6, tasks[6])


async def test_an_added_member_its_setup_already_scored_finishes_without_a_run(
    client, session, users, fake_catalogs
) -> None:
    """A task this setup scored in the benchmark before it was added again gets an open
    tile, and the sweep finishes it on that score."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[6]]
    )
    scored = (await _land(session, job, reward=0.5)).trial_id
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )
    assert appended.status_code == 200, appended.text
    assert [
        (c.ordinal, c.task_id, c.state)
        for c in await _cells(session, started["campaign_id"])
    ][6:] == [(6, tasks[6], "open")]
    await reconcile_campaigns(session)

    tile = (await _cells(session, started["campaign_id"]))[6]
    assert (tile.task_id, tile.state, tile.trial_id) == (tasks[6], "finished", scored)


async def test_an_add_that_settles_the_last_queued_score_still_appends_its_tile(
    client, session, users, fake_catalogs
) -> None:
    """When the add's own follow of a queued score finishes the last old tile, the added
    task still gets its tile and the campaign stays open on the grown total."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:2]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    first, second = await _cells(session, started["campaign_id"])
    await _land(session, await session.get(JobSubmission, first.job_id), reward=0.5)
    await drain_score_queue(session, rebuild=False)
    await session.commit()
    # Landed but not committed, so it stays queued and the add's own follow settles it.
    job = await session.get(JobSubmission, second.job_id)
    assert job is not None
    await _trial(session, job, reward=0.5)
    job.status = job.terminal_status = RunStatus.SUCCEEDED
    await session.flush()
    added, benchmark = (
        await session.get(Task, tasks[2]),
        await session.get(CustomBenchmark, UUID(benchmark_id)),
    )
    assert added is not None and benchmark is not None

    # The route's earlier commit would drain the score, so the add runs in this session.
    await _append_members(session, benchmark, [added])
    await _mark_member_boards(session, benchmark)
    await session.commit()

    cells = await _cells(session, started["campaign_id"])
    assert [(c.task_id, c.state) for c in cells] == [
        (tasks[0], "finished"),
        (tasks[1], "finished"),
        (tasks[2], "open"),
    ]
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None
    await session.refresh(campaign)
    assert (campaign.status, campaign.task_total) == ("open", 3)


async def test_a_start_not_yet_pinned_gets_no_tile_from_an_add(
    client, session, users, fake_catalogs
) -> None:
    """Pre-push review 2026-11-25: an add that tiled a `starting` campaign before its
    `_pin` made the pin collide; the add and the backfill leave such a start alone."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    # As `_reserve` commits it: the setup held, no tile pinned yet.
    starting = Campaign(
        custom_benchmark_id=UUID(benchmark_id),
        started_by=ADMIN,
        status="starting",
        setup={},
        harness="claude-code",
        harness_version="1",
        provider="anthropic",
        model="not-yet-pinned",
        task_total=6,
    )
    session.add(starting)
    await session.commit()
    added = await session.get(Task, tasks[6])
    assert added is not None

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )
    assert appended.status_code == 200, appended.text
    await _backfill(session)
    await session.commit()

    assert await _cells(session, str(starting.campaign_id)) == []


async def test_the_backfill_reads_a_version_save_it_waited_on(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path
) -> None:
    """One backfill statement kept the snapshot it took before it waited on a version
    save's locks, so it pinned the old version (PR 2782); the append reads the save."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        await seed.commit()
        benchmark_id, run, tasks = await _community(client, seed, fake_catalogs)
        started = await _start(client, benchmark_id, run)
        fixed = await _push_fix(client, seed, tmp_path, tasks[5])
        old, new = await seed.get(Task, tasks[5]), await seed.get(Task, fixed)
        assert old is not None and new is not None
        # Back on the old version with no tile, as a member added before the follow.
        await seed.execute(
            sa.update(CustomBenchmarkTask)
            .where(CustomBenchmarkTask.task_id == fixed)
            .values(task_id=old.task_id, task_digest=old.digest)
        )
        await seed.execute(
            sa.delete(CampaignTask).where(
                CampaignTask.campaign_id == UUID(started["campaign_id"]),
                CampaignTask.task_id.in_([old.task_id, fixed]),
            )
        )
        await seed.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(task_total=Campaign.task_total - 1)
        )
        await seed.commit()

    async with factory() as saving, factory() as backfilling, factory() as observer:
        # As `repoint_members` holds them: the benchmark, then its campaign.
        for table, key, value in (
            (CustomBenchmark, CustomBenchmark.benchmark_id, benchmark_id),
            (Campaign, Campaign.campaign_id, started["campaign_id"]),
        ):
            await saving.execute(
                sa.select(key).where(key == UUID(value)).with_for_update(of=table)
            )
        await saving.execute(
            sa.update(CustomBenchmarkTask)
            .where(CustomBenchmarkTask.task_id == old.task_id)
            .values(task_id=fixed, task_digest=new.digest)
        )
        pid = await backfilling.scalar(sa.text("SELECT pg_backend_pid()"))
        backfill = asyncio.create_task(_backfill(backfilling))
        # Review finding (Codex, polling) shown invalid: Postgres signals no lock wait,
        # and the bug needs the statement to start before the save commits; a timeout
        # also passes on the old single statement (Tests rule 8). Bounded, test only.
        wait_event = None
        for _ in range(100):
            wait_event = await observer.scalar(
                sa.text(
                    "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                ).bindparams(pid=pid)
            )
            await observer.rollback()
            if wait_event == "Lock":
                break
            await asyncio.sleep(0.01)
        assert wait_event == "Lock", "the backfill never waited on the save"
        await saving.commit()
        await backfill
        await backfilling.commit()

    async with factory() as check:
        cells = await _cells(check, started["campaign_id"])
        campaign = await check.get(Campaign, UUID(started["campaign_id"]))
    assert [(c.ordinal, c.task_id) for c in cells][-1] == (5, fixed)
    assert campaign is not None and campaign.task_total == 6


async def _backfill(session) -> None:
    """Run the statements migration 7d41c0e9a5b3 runs, loaded from its file."""
    path = Path(__file__).parents[1] / "migrations/versions"
    spec = importlib.util.spec_from_file_location(
        "take_added", path / "20261125_campaigns_take_added_members.py"
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    for statement in migration.BACKFILL:
        await session.execute(sa.text(statement))


async def test_a_batch_add_keeps_member_order_in_the_service_and_the_backfill(
    client, session, users, fake_catalogs
) -> None:
    """Two members appended in one request get tiles in member order after the last
    ordinal, and the migration's backfill orders them the same."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:4]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    batch = [await session.get(Task, tasks[6]), await session.get(Task, tasks[4])]
    assert all(task is not None for task in batch)

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={
            "tasks": [
                {"task_id": str(task.task_id), "digest": task.digest}
                for task in batch
                if task is not None
            ]
        },
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    expected = [(4, tasks[6]), (5, tasks[4])]
    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id) for c in cells][-2:] == expected
    # The same two members untiled again, as the backfill found them.
    campaign_id = UUID(started["campaign_id"])
    await session.execute(
        sa.delete(CampaignTask).where(
            CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal >= 4
        )
    )
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == campaign_id)
        .values(task_total=4)
    )
    await _backfill(session)
    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id) for c in cells][-2:] == expected
    campaign = await session.get(Campaign, campaign_id)
    assert campaign is not None
    await session.refresh(campaign)
    assert campaign.task_total == 6


@pytest.mark.parametrize("failing_step", ["lock_campaigns", "follow_added_members"])
async def test_an_add_whose_follow_failed_still_reaches_the_live_campaign(
    client, session, users, fake_catalogs, monkeypatch, failing_step
) -> None:
    """A follow savepoint that fails before or after its add still commits the edit, and
    the second pass gives the live campaign its tile and the grown total."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None
    real, calls = getattr(campaign_cells, failing_step), [0]

    async def failing(*args, **kwargs) -> None:
        """Fail the step's first call (an add after it ran), as lost savepoints do."""
        calls[0] += 1
        if calls[0] == 1 and failing_step == "lock_campaigns":
            raise RuntimeError("lost savepoint")
        await real(*args, **kwargs)
        if calls[0] == 1:
            raise RuntimeError("lost savepoint")

    monkeypatch.setattr(campaign_cells, failing_step, failing)

    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )

    assert appended.status_code == 200, appended.text
    assert calls[0] >= 1
    cells = await _cells(session, started["campaign_id"])
    assert [(c.ordinal, c.task_id) for c in cells][-1] == (6, tasks[6])
    campaign = await session.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None
    await session.refresh(campaign)
    assert campaign.task_total == 7


async def test_a_follow_that_fails_after_its_add_returned_reports_no_add(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A recount failing after the add returned rolls the tile back, so the follow
    reports no add and its caller's fallback runs."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=7)
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:6]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run)
    added = await session.get(Task, tasks[6])
    assert added is not None
    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(added.task_id), "digest": added.digest}]},
        headers=as_user(ADMIN),
    )
    assert appended.status_code == 200, appended.text
    # The added member untiled again, so the follow below has it to add.
    campaign_id = UUID(started["campaign_id"])
    await session.execute(
        sa.delete(CampaignTask).where(
            CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 6
        )
    )
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == campaign_id)
        .values(task_total=6)
    )

    async def moved(*args, **kwargs) -> set[UUID]:
        """A queued score that moved the live campaign, so the recount runs."""
        return {campaign_id}

    seen: list[UUID] = []

    async def failing(session, *args, **kwargs) -> None:
        """Note the tile the add wrote, then fail as a lost savepoint does."""
        tile = sa.select(CampaignTask.task_id).where(
            CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 6
        )
        seen.extend(await session.scalars(tile))
        raise RuntimeError("lost savepoint")

    monkeypatch.setattr(campaign_cells, "follow_jobs", moved)
    monkeypatch.setattr(campaign_cells, "recount_campaigns", failing)

    result = await campaign_cells.follow_queued_jobs(
        session, [uuid4()], [campaign_id], adding=True
    )

    assert seen == [tasks[6]]
    assert result is False
    cells = await _cells(session, started["campaign_id"])
    assert [c.ordinal for c in cells][-1] == 5
    campaign = await session.get(Campaign, campaign_id)
    assert campaign is not None
    await session.refresh(campaign)
    assert campaign.task_total == 6
