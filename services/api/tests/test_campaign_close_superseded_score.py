"""A close adopting a score that a racing regrade replaces leaves its tile open."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import NamedTuple
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_campaign_carried_follow import _drop_member, _members
from test_campaign_cells import OTHER_JUDGE, _finish, _grading, _land, _trial
from test_campaign_close_lock_order import _lock_events, _statements
from test_campaign_closed_benchmark_follow import _close, _publish_holding
from test_campaign_follow_asks import _committed, _count_wakes
from test_campaign_outside_scores import OPUS_JUDGE, _outside
from test_campaigns_api import ADMIN
from test_campaigns_convert_api import _carried
from test_campaigns_custom_api import _community, _push_fix, _start
from test_transaction_lock_order import _deadlocks

from ge_api.db.tables import (
    AnalyzeGroupStats,
    Campaign,
    CustomBenchmarkTask,
    JobSubmission,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.services import campaigns
from ge_api.services.benchmark_publishing import set_published
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

#: What a backend waiting on a lock holds or asks for, with its relation and mode.
_WAITERS = sa.text("""
    SELECT w.pid, left(w.query, 90) AS query, l.locktype, l.mode, l.granted,
           l.relation::regclass::text AS relation, pg_blocking_pids(w.pid) AS blockers
    FROM pg_stat_activity w JOIN pg_locks l ON l.pid = w.pid
    WHERE w.datname = current_database() AND w.pid <> pg_backend_pid()
      AND w.wait_event_type = 'Lock' AND (NOT l.granted OR l.locktype = 'tuple')
""")


class _Scene(NamedTuple):
    """The committed Community campaign whose carried tile a close then reopens."""

    factory: async_sessionmaker
    campaign_id: UUID
    holder: UUID
    member: UUID
    older_job: UUID
    older_trial: UUID
    newer_trial: UUID
    wakes: list
    woken: int


async def _store_holder_board(client, session, holder, run, member) -> None:
    """Commit a finished score of the holder's member on another judge, which the real
    projection answers by storing the holder's board row (the setup fails if not)."""
    source = {"custom_benchmark_id": str(holder)}
    [marking] = await _outside(client, session, source, run, [member], key="mark")
    scored = await _trial(session, marking, reward=0.1)
    scored.evaluation_config = {**scored.evaluation_config, "judge": OPUS_JUDGE}
    await _finish(session, marking)
    stored = await session.scalar(
        sa.select(sa.func.count())
        .select_from(AnalyzeGroupStats)
        .where(AnalyzeGroupStats.benchmark_id == holder)
    )
    assert stored, "setup: no board row was stored for the holder; not the variant"


async def _print_waiters(factory) -> None:
    """Print the locks of every backend waiting on one, as a result to read."""
    async with factory() as probe:
        rows = (await probe.execute(_WAITERS)).mappings().all()
    print("DIAG waiting backends:", len(rows))
    for row in rows:
        print("DIAG waiter lock:", dict(row))


async def _scene(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path, stored=False
):
    """A tile carried from the member's second version, published only by the holder,
    with a public first version's score to adopt; *stored* commits a holder's board."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    wakes = _count_wakes(monkeypatch)
    async with factory() as seed:
        benchmark_id, run, tasks = await _community(client, seed, fake_catalogs)
        await seed.commit()
        source = {"custom_benchmark_id": benchmark_id}
        [older_job] = await _outside(client, seed, source, run, [tasks[-1]], key="old")
        older_job_id = older_job.job_id
        older = await _land(seed, older_job, reward=0.5)
        await seed.refresh(older)
        older_trial = older.trial_id
        member = await _push_fix(client, seed, tmp_path, tasks[-1])
        held = await seed.scalar(
            sa.select(CustomBenchmarkTask.task_id).where(
                CustomBenchmarkTask.benchmark_id == UUID(benchmark_id),
                CustomBenchmarkTask.task_id == member,
            )
        )
        assert held == member, "setup: the pushed fix did not replace the member"
        hidden = await client.patch(
            f"/tasks/{member}/visibility",
            json={"visibility": "private"},
            headers=as_user(ADMIN),
        )
        assert hidden.status_code == 200, (
            f"setup: the hide route refused: {hidden.text}"
        )
        [newer_job] = await _outside(client, seed, source, run, [member], key="new")
        newer = await _land(seed, newer_job, reward=0.75)
        await seed.refresh(newer)
        newer_trial = newer.trial_id
        first = await seed.get_one(Task, tasks[-1], populate_existing=True)
        second = await seed.get_one(Task, member, populate_existing=True)
        assert (first.org, first.name) == (second.org, second.name)
        assert first.version < second.version
        assert second.visibility == TaskVisibility.PRIVATE, (
            "setup: the hide did not hold"
        )
        first.visibility = TaskVisibility.BENCHMARK
        await seed.commit()
        started = await _start(client, benchmark_id, run)
        campaign_id = UUID(started["campaign_id"])
        tile = await _carried(seed, campaign_id, member)
        assert (tile.state, tile.trial_id) == ("finished", newer_trial), (
            "setup: the start did not carry the newer version's score"
        )
        holder = await _publish_holding(client, seed, UUID(benchmark_id), member)
        _, members = await _members(seed, campaign_id)
        await _drop_member(client, UUID(benchmark_id), members, member)
        tile = await _carried(seed, campaign_id, member)
        assert (tile.state, tile.trial_id) == ("finished", newer_trial), (
            "setup: the holder's publication did not keep the carried score"
        )
        if stored:
            await _store_holder_board(client, seed, holder, run, member)
            tile = await _carried(seed, campaign_id, member)
            assert (tile.state, tile.trial_id) == ("finished", newer_trial), (
                "setup: the holder's board projection moved the carried tile"
            )
        outcome = await seed.get_one(TrialOutcome, older_trial)
        assert outcome.authoritative, "setup: the alternate score is not authoritative"
    return _Scene(
        factory,
        campaign_id,
        holder,
        member,
        older_job_id,
        older_trial,
        newer_trial,
        wakes,
        len(wakes),
    )


async def _regrade(scene: _Scene, session) -> None:
    """Commit a regrade of the alternate score's job under another judge, which
    replaces that score as the authoritative grade of its run."""
    job = await session.get_one(JobSubmission, scene.older_job)
    trial = await session.get_one(Trial, scene.older_trial)
    replacement = await _grading(session, job, trial, judge=OTHER_JUDGE["env"])
    wrong_judge = await _trial(session, replacement, reward=0.25)
    wrong_judge.evaluation_config = {
        **wrong_judge.evaluation_config,
        "judge": OPUS_JUDGE,
    }
    await _finish(session, replacement)


@pytest.mark.parametrize(
    ("racing", "stored"),
    [(True, False), (False, False), (True, True), (False, True)],
    ids=["racing", "control", "racing-stored", "control-stored"],
)
async def test_a_close_adopting_a_score_a_regrade_replaces_leaves_the_tile_open(
    racing,
    stored,
    client,
    api_app,
    isolated_engine,
    monkeypatch,
    fake_catalogs,
    tmp_path,
) -> None:
    """The close reopens the tile and reads the alternate score; a regrade commits
    before the close writes it, so the tile must not end on the replaced score."""
    scene = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs, tmp_path, stored
    )
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    reached, proceed = asyncio.Event(), asyncio.Event()
    if not racing:
        proceed.set()
    async with AsyncExitStack() as stack:
        deadlocks = stack.enter_context(_deadlocks(isolated_engine))
        closing = await stack.enter_async_context(scene.factory())
        grading = await stack.enter_async_context(scene.factory())
        carry = campaigns._carry

        async def observe(session, *args, **kwargs):
            """Hold the close after its adoption read, before it writes the tile."""
            if session is closing:
                reached.set()
                await proceed.wait()
            return await carry(session, *args, **kwargs)

        monkeypatch.setattr(campaigns, "_carry", observe)

        async def close() -> None:
            """Unpublish the holder, the real close, in its own committed session."""
            await set_published(closing, principal, scene.holder, published=False)
            await closing.commit()

        async def regrade() -> None:
            """Commit the regrade in its own session."""
            await _regrade(scene, grading)

        closer = asyncio.create_task(close())
        watcher = asyncio.create_task(reached.wait())
        regrader: asyncio.Task | None = None
        try:
            await asyncio.wait(
                {watcher, closer}, timeout=30, return_when=asyncio.FIRST_COMPLETED
            )
            assert reached.is_set(), (
                "no red evidence: the close never reached its adoption write, "
                f"done={closer.done()} error={closer.done() and closer.exception()!r}"
            )
            if racing:
                regrader = asyncio.create_task(regrade())
                await asyncio.wait({regrader}, timeout=6)
                print("DIAG regrader_done_after_6s =", regrader.done())
                if not regrader.done():
                    await _print_waiters(scene.factory)
                    await asyncio.wait({regrader}, timeout=9)
                # Review finding shown invalid: with the close's owner fence removed the
                # regrade does not wait (`regrader_done_after_6s = True`) and this leg
                # fails at its final assert, finished != open; the final tile state
                # alone catches a close committing the superseded score.
                proceed.set()
                await asyncio.wait_for(closer, 30)
            else:
                await asyncio.wait_for(closer, 30)
                async with scene.factory() as between:
                    tile = await _carried(between, scene.campaign_id, scene.member)
                assert (tile.state, tile.trial_id) == ("finished", scene.older_trial), (
                    "no control: the close did not adopt the alternate score"
                )
                regrader = asyncio.create_task(regrade())
            await asyncio.wait_for(regrader, 60)
        finally:
            proceed.set()
            pending = [t for t in (watcher, closer, regrader) if t is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    assert not deadlocks, deadlocks
    async with scene.factory() as check:
        replaced = await check.get_one(
            TrialOutcome, scene.older_trial, populate_existing=True
        )
        assert not replaced.authoritative, (
            "setup: the regrade did not replace the score"
        )
        tile = await _carried(check, scene.campaign_id, scene.member)
        campaign = await check.get_one(
            Campaign, scene.campaign_id, populate_existing=True
        )
        held = await check.get(TrialOutcome, tile.trial_id) if tile.trial_id else None
    print(
        f"DIAG tile={tile.state} trial={tile.trial_id} replaced={scene.older_trial} "
        f"newer={scene.newer_trial} tile_outcome_authoritative="
        f"{held.authoritative if held else None}"
    )
    assert (tile.state, tile.trial_id) == ("open", None)
    assert (campaign.status, campaign.fired_at) == ("filling", None)
    assert len(scene.wakes) == scene.woken


async def test_a_close_without_matching_tiles_has_no_campaign_locks(
    client, session, users, fake_catalogs
) -> None:
    """Measure a real close of a published benchmark with no campaigns or scores."""
    benchmark_id, _, _ = await _community(client, session, fake_catalogs, count=2)
    with _statements(session) as statements:
        await _close(client, UUID(benchmark_id), "unpublish")
    assert not _lock_events(statements)
    print(f"no-match close SQL statements={len(statements)}")
