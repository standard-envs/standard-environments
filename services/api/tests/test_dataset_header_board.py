"""A dataset's stored rounds are a board: every event that can change them marks the
header, and one rebuild step writes them again."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from analyze_board_support import starts  # noqa: F401  (a fixture)
from dataset_reads_api_support import READER, _member, _publication
from owned_run_deletion_feedback_support import stop_tasks
from skill2env_support import add_generation, stamp_historical_unapproved_tasks
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import FINISHED, _board, _dataset, _group, _round
from test_score_projection import _sessions

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeBoardPart,
    CanonicalDatasetTask,
    JobSubmission,
    LeaderboardGroup,
    ScoreRefreshQueue,
    Skill2EnvTaskOrigin,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    Task,
    Trial,
    TrialReward,
    User,
)
from ge_api.services import analyze_stats, stored_dataset_rounds
from ge_api.services.analyze_parts import MARK, marks_of
from ge_api.services.analyze_rebuild import (
    REBUILD_KEY,
    RebuildPass,
    ask_owed_rebuilds,
    rebuild_owner,
)
from ge_api.services.analyze_stats import backfill_dataset_headers
from ge_api.services.group_owners import dataset_owner
from ge_api.services.score_projection import project_queued
from ge_api.services.stored_dataset_rounds import dataset_rounds_for_store
from ge_api.testing import drain_score_queue, statement_log, worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Role


async def _dataset_copy(session, first: UUID, group: UUID, seed: str) -> UUID:
    """Another published dataset pinning *first*'s member tasks and saving its public
    group under the same id: a second holder of its families."""
    definition = await session.scalar(
        sa.select(LeaderboardGroup.definition).where(
            LeaderboardGroup.dataset_id == first
        )
    )
    second = await _publication(session, name=f"copy-{seed}", seed=seed, task_count=2)
    pinned = await session.scalars(
        sa.select(CanonicalDatasetTask).where(CanonicalDatasetTask.dataset_id == first)
    )
    columns = CanonicalDatasetTask.__table__.columns.keys()
    for row in pinned.all():
        values = {c: getattr(row, c) for c in columns}
        session.add(CanonicalDatasetTask(**{**values, "dataset_id": second}))
    session.add(dataset_owner(second, "public", None).row(group, 0, definition))
    await session.flush()
    return second


async def _header(session, dataset):
    """The dataset's header row as it is now, or None."""
    return await session.get(StoredDatasetRounds, dataset, populate_existing=True)


async def _rows(session, dataset) -> int:
    """How many stored round rows the dataset holds."""
    return await session.scalar(
        sa.select(sa.func.count()).where(StoredDatasetRoundRow.dataset_id == dataset)
    )


async def _marks(session, dataset, owed: bool = False) -> dict:
    """The header's mark by board id; empty when it has none or no header exists."""
    header = await _header(session, dataset)
    return {} if header is None else await marks_of(session, [header.board_id], owed)


async def test_a_run_end_builds_the_rows_of_a_dataset_no_group_compares(session, users):
    """No saved group compares the family, yet the run's trials reach the header."""
    dataset, members, _ = await _dataset(session)
    assert await _header(session, dataset) is None
    trials = [trial for trial, _ in await _round(session, members)]

    await drain_score_queue(session)

    header = await _header(session, dataset)
    assert header is not None and header.stored_at is not None
    assert sorted(header.trial_ids) == sorted(trials)
    built = await dataset_rounds_for_store(session, dataset)
    assert built.rounds and await _rows(session, dataset) == len(built.rounds)
    assert await marks_of(session, [header.board_id]) == {}


async def test_a_dataset_with_a_group_still_builds_its_header(session, users):
    """The header arm adds to a group's boards and takes none from them."""
    dataset, members, _ = await _dataset(session)
    await _group(session, dataset, members)
    trials = [trial for trial, _ in await _round(session, members)]

    await drain_score_queue(session)

    header = await _header(session, dataset)
    assert sorted(header.trial_ids) == sorted(trials)


async def test_a_family_the_dataset_does_not_hold_does_not_mark_its_header(
    session, users
):
    """A pool-counted trial on a family the dataset lacks marks no header; one on a
    family it holds does."""
    dataset, members, _ = await _dataset(session)
    away = await _publication(session, name="away", seed="a", task_count=1)
    other = await _member(session, away, ordinal=0, seed="a")
    [(held, held_job)] = await _round(session, members[:1], rewards=(1.0,))
    [(_, away_job)] = await _round(session, [other], rewards=(1.0,), start=5)
    owner_only = sa.update(Trial).where(Trial.trial_id == held)
    await session.execute(owner_only.values(owner_only=True))
    families = [(members[0].org, members[0].name), (other.org, other.name)]

    await analyze_stats.mark_family_boards(session, families, jobs=[held_job, away_job])
    assert await _header(session, dataset) is None

    await session.execute(owner_only.values(owner_only=False))
    await analyze_stats.mark_family_boards(session, families, jobs=[held_job, away_job])
    assert await _marks(session, dataset)


@pytest.mark.parametrize(
    "change", ["task_private", "review_state", "purge", "owner_only", "rescore"]
)
async def test_every_change_the_rounds_read_marks_the_header(session, users, change):
    """Each input the rounds read, moved with no group on the dataset, leaves the
    header marked and owed, so the rebuild the drain asks for writes the rows again."""
    dataset, members, _ = await _dataset(session)
    if change == "review_state":
        members[1].visibility = TaskVisibility.LISTED
        members[1].provenance = TaskProvenance.CONTRIBUTED
        members[1].state = ReviewState.ACCEPTED
        await session.flush()
    (first, job), (second, _) = await _round(session, members)
    await drain_score_queue(session)
    assert await _marks(session, dataset) == {}
    session.sync_session.info.pop(REBUILD_KEY, None)
    if change == "task_private":
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == members[0].task_id)
            .values(visibility=TaskVisibility.PRIVATE)
        )
    elif change == "review_state":
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == members[1].task_id)
            .values(state=ReviewState.REJECTED)
        )
    elif change == "purge":
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job)
            .values(purged_at=FINISHED)
        )
    elif change == "owner_only":
        await session.execute(
            sa.update(Trial).where(Trial.trial_id == first).values(owner_only=True)
        )
    else:
        await session.execute(
            sa.update(TrialReward)
            .where(TrialReward.trial_id == second)
            .values(value=0.9)
        )
    assert await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))

    await drain_score_queue(session, rebuild=False)

    assert await _marks(session, dataset, owed=True)
    assert ("dataset", dataset) in session.sync_session.info[REBUILD_KEY]


async def test_approving_a_skill2env_task_marks_the_header(session, users):
    """The approval alone adds the task's trials to the pool, so it marks the header."""
    dataset, members, _ = await _dataset(session)
    generation = await add_generation(session, READER)
    await stamp_historical_unapproved_tasks(session, members[0])
    session.add(
        Skill2EnvTaskOrigin(
            task_id=members[0].task_id,
            digest=members[0].digest,
            generation_id=generation.generation_id,
        )
    )
    await session.flush()
    await _round(session, members)
    await drain_score_queue(session)
    assert await _marks(session, dataset) == {}

    await session.execute(
        sa.update(Skill2EnvTaskOrigin)
        .where(Skill2EnvTaskOrigin.task_id == members[0].task_id)
        .values(security_approved_at=FINISHED)
    )
    members[0].generated_origin = "approved"
    await session.flush()
    await drain_score_queue(session, rebuild=False)

    assert await _marks(session, dataset, owed=True)


async def test_a_publish_marks_the_header_and_a_group_save_does_not(session, users):
    """A publish can change the member tasks the rounds are over; a Standard group save
    cannot, so it leaves the header as it was."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    assert await _marks(session, dataset) == {}

    await analyze_stats.mark_dataset_boards(session, dataset, {group})
    assert await _marks(session, dataset) == {}

    await analyze_stats.mark_dataset_boards(session, dataset)
    ((_, why),) = (await _marks(session, dataset, owed=True)).values()
    assert why == analyze_stats.DEFINITION


async def test_a_publish_of_a_dataset_with_no_header_makes_it_marked(session, users):
    """A publish makes the unbuilt header and marks it, so the first rebuild builds."""
    dataset = await _publication(session, name="fresh", seed="fresh", task_count=1)
    assert await _header(session, dataset) is None

    await analyze_stats.mark_dataset_boards(session, dataset)

    header = await _header(session, dataset)
    assert header.stored_at is None and await _marks(session, dataset, owed=True)


async def test_the_start_pass_makes_and_marks_unbuilt_headers_in_one_batch(
    session, users
):
    """Two headerless datasets get a header and an owed data mark in one batched pass,
    with no rows and no queue row; a second pass marks none."""
    one = await _publication(session, name="start-a", seed="a", task_count=1)
    two = await _publication(session, name="start-b", seed="b", task_count=1)
    assert [await _header(session, one), await _header(session, two)] == [None, None]

    with statement_log(session) as statements:
        made = await backfill_dataset_headers(_sessions(session))

    assert made == 2
    writes = [
        s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE"))
    ]
    assert len(writes) == 2
    assert "stored_dataset_rounds" in writes[0] and "analyze_board_parts" in writes[1]
    headers = [await _header(session, dataset) for dataset in (one, two)]
    assert all(h.stored_at is None and not h.trial_ids for h in headers)
    assert len({h.board_id for h in headers}) == 2
    assert set(await marks_of(session, [h.board_id for h in headers], owed=True)) == {
        h.board_id for h in headers
    }
    assert [await _rows(session, dataset) for dataset in (one, two)] == [0, 0]
    assert list(await session.scalars(sa.select(ScoreRefreshQueue))) == []

    assert await backfill_dataset_headers(_sessions(session)) == 0


async def test_the_first_event_on_a_placeholder_marks_and_builds_it(session, users):
    """The start-up backfill creates and marks an unbuilt header, one rebuild builds it,
    and the next start pass skips the built header."""
    dataset, members, _ = await _dataset(session)
    # Draining the members' queue rows makes a header; delete it to stand in for a
    # dataset published before headers existed.
    await drain_score_queue(session)
    await session.execute(sa.delete(StoredDatasetRounds))
    assert await backfill_dataset_headers(_sessions(session)) == 1
    placeholder = await _header(session, dataset)
    assert placeholder.stored_at is None and await _marks(session, dataset, owed=True)
    trials = [trial for trial, _ in await _round(session, members)]

    await drain_score_queue(session, rebuild=False)
    assert await _marks(session, dataset, owed=True)
    assert (await _header(session, dataset)).stored_at is None

    assert await rebuild_owner(_sessions(session), "dataset", dataset) == RebuildPass()
    built = await _header(session, dataset)
    assert built.board_id == placeholder.board_id and built.stored_at is not None
    assert sorted(built.trial_ids) == sorted(trials) and await _rows(session, dataset)
    assert await _marks(session, dataset) == {}
    assert await backfill_dataset_headers(_sessions(session)) == 0


async def test_a_failed_header_build_keeps_the_rows_and_the_mark(
    session, users, monkeypatch, caplog
):
    """The previous rows stay served and the mark stays owed; the pass reports the
    failed step so its workflow runs again, and the pass after the fix clears it."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    before = await _header(session, dataset)
    kept = (before.stored_at, sorted(before.trial_ids), await _rows(session, dataset))
    await _round(session, members, start=10)
    await drain_score_queue(session, rebuild=False)
    assert await _marks(session, dataset, owed=True)

    async def broken(*args, **kwargs):
        """Fail as a database error would."""
        raise RuntimeError("rounds failed")

    real = analyze_stats.dataset_rounds_for_store
    monkeypatch.setattr(analyze_stats, "dataset_rounds_for_store", broken)
    with caplog.at_level(logging.WARNING):
        failed = await rebuild_owner(_sessions(session), "dataset", dataset)

    assert failed == RebuildPass(failed=True)
    after = await _header(session, dataset)
    assert (
        after.stored_at,
        sorted(after.trial_ids),
        await _rows(session, dataset),
    ) == kept
    assert await _marks(session, dataset, owed=True)
    assert "rounds failed" in caplog.text
    monkeypatch.setattr(analyze_stats, "dataset_rounds_for_store", real)
    assert await rebuild_owner(_sessions(session), "dataset", dataset) == RebuildPass()
    assert await _marks(session, dataset) == {}
    assert len((await _header(session, dataset)).trial_ids) > len(kept[1])


@pytest.mark.parametrize("seeded", [False, True], ids=["placeholder", "built header"])
async def test_a_mark_made_while_the_rows_build_waits_for_nobody_and_survives(
    isolated_engine, monkeypatch, seeded: bool
) -> None:
    """A run end marks the header while another process holds it to rebuild: it is not
    refused, and its newer mark outlives the pass and drives one more."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    async with factory() as seeding:
        seeding.add(User(user_id=READER, role=Role.CONTRIBUTOR))
        seeding.add(User(user_id="dev-admin", role=Role.ADMIN))
        await seeding.flush()
        dataset, members, _ = await _dataset(seeding)
        await _round(seeding, members)
        await seeding.execute(
            sa.text("UPDATE canonical_dataset_tasks SET app_identities = '{}'")
        )
        if seeded:
            await drain_score_queue(seeding)
        else:
            await backfill_dataset_headers(factory)
            await drain_score_queue(seeding, rebuild=False)
        await seeding.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[UUID] = []
    original = analyze_stats.dataset_rounds_for_store

    async def paused_after_scoring(session, dataset_id):
        """Hold the first build between its scoring and its writes."""
        first = not calls
        calls.append(dataset_id)
        built = await original(session, dataset_id)
        if first:
            entered.set()
            await release.wait()
        return built

    monkeypatch.setattr(analyze_stats, "dataset_rounds_for_store", paused_after_scoring)
    if seeded:
        async with factory() as marking:
            await _round(marking, members, start=5)
            await drain_score_queue(marking, rebuild=False)
            await marking.commit()
    async with factory() as writer:
        tasks = [asyncio.create_task(rebuild_owner(factory, "dataset", dataset))]
        try:
            await asyncio.wait_for(entered.wait(), 10)
            assert len(calls) == 1
            await writer.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            await _round(writer, members, start=20)
            await drain_score_queue(writer, rebuild=False)
            await writer.commit()
            owed = await _marks(writer, dataset, owed=True)
            release.set()
            first_pass = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        except DBAPIError as refused:
            assert getattr(refused.orig, "sqlstate", None) != "55P03", "marker waited"
            raise
        finally:
            release.set()
            await stop_tasks(tasks)
        assert owed and first_pass == [RebuildPass(again=True)]
        assert await _marks(writer, dataset, owed=True)
        assert await rebuild_owner(factory, "dataset", dataset) == RebuildPass()
        assert await _marks(writer, dataset) == {}
        fresh = await original(writer, dataset)
        header = await _header(writer, dataset)
        assert sorted(header.trial_ids) == sorted(fresh.trial_ids)
        assert await _rows(writer, dataset) == len(fresh.rounds)
        assert len(calls) == 2


async def test_a_trial_with_a_nan_cost_stops_at_the_projection_for_every_board(
    session, users, caplog
):
    """A NaN cost fails the family's projection before any board is marked, and the
    queue row stays; the drain after the value is fixed marks and builds the boards."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    (first, _), _ = await _round(session, members)
    await drain_score_queue(session)
    before = await _header(session, dataset)
    board = await _board(session, dataset, group)
    kept = (sorted(before.trial_ids), await _rows(session, dataset), board.trial_ids)
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == first)
        .values(
            cost_usd=sa.literal_column("'NaN'::numeric"),
            cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        )
    )

    with caplog.at_level(logging.WARNING):
        await drain_score_queue(session)

    assert "invalid input syntax for type json" in caplog.text
    after = await _header(session, dataset)
    assert (sorted(after.trial_ids), await _rows(session, dataset)) == kept[:2]
    assert (await _board(session, dataset, group)).trial_ids == kept[2]
    assert await _marks(session, dataset) == {}
    assert await marks_of(session, [board.board_id]) == {}
    assert await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))

    await session.execute(
        sa.update(Trial).where(Trial.trial_id == first).values(cost_usd=0.5)
    )
    await _round(session, members, start=10)
    await drain_score_queue(session)
    assert len((await _header(session, dataset)).trial_ids) > len(kept[0])


async def test_the_start_up_pass_makes_and_marks_unbuilt_headers(session, users):
    """The start-up pass gives each headerless dataset an unbuilt header marked owed,
    and the next start keeps those headers and asks nothing twice."""
    one = await _publication(session, name="boot-a", seed="a", task_count=1)
    two = await _publication(session, name="boot-b", seed="b", task_count=1)

    await project_queued(_sessions(session))

    headers = [await _header(session, dataset) for dataset in (one, two)]
    assert all(h is not None and h.stored_at is None for h in headers)
    assert set(await marks_of(session, [h.board_id for h in headers], owed=True)) == {
        h.board_id for h in headers
    }
    await project_queued(_sessions(session))
    assert [(await _header(session, d)).board_id for d in (one, two)] == [
        h.board_id for h in headers
    ]


async def test_a_drain_that_fails_marking_the_header_recovers_at_the_next_start(
    session, users, monkeypatch
):
    """The failed drain keeps its queue row and makes no header; the start-up pass
    projects the row, which makes the header and marks it."""
    # One family: the shared test transaction would show a second queued family to the
    # first one's commit, which production's separate transactions never do.
    dataset, members, _ = await _dataset(session, tasks=1)
    await _round(session, members, rewards=(1.0,))
    await drain_score_queue(session)
    await session.execute(sa.delete(StoredDatasetRounds))
    await _round(session, members, rewards=(0.5,), start=10)

    async def broken(*args, **kwargs):
        """Fail as a database error would."""
        raise RuntimeError("header failed")

    real = analyze_stats.create_dataset_headers
    monkeypatch.setattr(analyze_stats, "create_dataset_headers", broken)
    await drain_score_queue(session, rebuild=False)
    assert await _header(session, dataset) is None
    assert await session.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))

    monkeypatch.setattr(analyze_stats, "create_dataset_headers", real)
    await project_queued(_sessions(session))

    assert await _marks(session, dataset, owed=True)
    assert (await _header(session, dataset)).stored_at is None
    assert not await session.scalar(
        sa.select(sa.func.count(ScoreRefreshQueue.queue_id))
    )


async def test_a_failed_backfill_logs_an_error_with_its_exception(
    session, users, monkeypatch, caplog
):
    """The failure reaches Error Reporting as an ERROR record carrying the exception,
    makes no header, and raises nothing into the start pass."""
    await _dataset(session)

    async def broken(*args, **kwargs):
        """Fail as a database error would."""
        raise RuntimeError("header insert failed")

    monkeypatch.setattr(analyze_stats, "create_dataset_headers", broken)
    with caplog.at_level(logging.WARNING):
        made = await backfill_dataset_headers(_sessions(session))

    assert made == 0
    (record,) = [r for r in caplog.records if "backfill failed" in r.getMessage()]
    assert record.levelno == logging.ERROR
    assert record.exc_info and "header insert failed" in str(record.exc_info[1])


async def test_the_start_pass_logs_no_created_count_when_the_backfill_failed(
    session, users, monkeypatch, caplog
):
    """A failed backfill leaves no `created ... headers=0` line, which would read as a
    pass that found nothing to make; a working one logs its count."""
    await _publication(session, name="count-a", seed="a", task_count=1)

    async def broken(*args, **kwargs):
        """Fail as a database error would."""
        raise RuntimeError("header insert failed")

    real = analyze_stats.create_dataset_headers
    monkeypatch.setattr(analyze_stats, "create_dataset_headers", broken)
    with caplog.at_level(logging.INFO):
        await project_queued(_sessions(session))
    assert not [r for r in caplog.records if "created dataset rounds" in r.getMessage()]

    monkeypatch.setattr(analyze_stats, "create_dataset_headers", real)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await project_queued(_sessions(session))
    (line,) = [r for r in caplog.records if "created dataset rounds" in r.getMessage()]
    assert line.getMessage().endswith("headers=1")


async def test_the_start_pass_starts_an_owner_whose_only_mark_is_the_header(
    session,
    users,
    starts,  # noqa: F811
):
    """A publish whose start was lost leaves the header as the only mark; the start
    pass finds it through the dataset owner's header table and asks one rebuild."""
    dataset, members, _ = await _dataset(session)
    await _round(session, members)
    await drain_score_queue(session)
    assert await _marks(session, dataset) == {}
    await analyze_stats.mark_dataset_boards(session, dataset)
    await session.commit()
    await asyncio.sleep(0)
    # The commit's own start never reached Temporal.
    starts.clear()
    header = await _header(session, dataset)
    only = await session.scalars(
        sa.select(AnalyzeBoardPart.board_id).where(AnalyzeBoardPart.part == MARK)
    )
    assert list(only) == [header.board_id]

    asked = await ask_owed_rebuilds(worker_sessions(session))
    await asyncio.sleep(0)
    assert (asked, starts) == (1, [("dataset", dataset)])

    assert await rebuild_owner(_sessions(session), "dataset", dataset) == RebuildPass()
    assert await ask_owed_rebuilds(worker_sessions(session)) == 0


async def _header_statements(session, families, jobs) -> int:
    """How many statements touching the header table one mark of *families* sends."""
    with statement_log(session) as statements:
        await analyze_stats.mark_family_boards(session, families, jobs=jobs)
    await session.commit()
    return sum("stored_dataset_rounds" in s for s in statements)


async def test_headerless_datasets_cost_two_statements_more_however_many_there_are(
    session, users
):
    """Two datasets without headers, then five more at once, each add the one insert and
    one read that make them, and a header lookup costs the same for two or seven."""

    first, members, families = await _dataset(session)
    group = await _group(session, first, members)
    jobs = [job for _, job in await _round(session, members)]
    held = [first, await _dataset_copy(session, first, group, "h1")]
    # The commit's own drain makes their headers; delete them to stand in for none yet.
    await session.commit()
    await session.execute(sa.delete(StoredDatasetRounds))
    assert [await _header(session, d) for d in held] == [None, None]

    cold_two = await _header_statements(session, families, jobs)
    steady_two = await _header_statements(session, families, jobs)

    held += [await _dataset_copy(session, first, group, f"h{i}") for i in range(2, 7)]
    await session.commit()
    await session.execute(
        sa.delete(StoredDatasetRounds).where(
            StoredDatasetRounds.dataset_id.in_(held[2:])
        )
    )
    assert [await _header(session, d) for d in held[2:]] == [None] * 5
    assert all([await _header(session, d) for d in held[:2]])
    cold_seven = await _header_statements(session, families, jobs)
    steady_seven = await _header_statements(session, families, jobs)

    assert all([await _marks(session, d, owed=True) for d in held])
    assert (cold_two, cold_seven) == (steady_two + 2, steady_seven + 2)
    assert steady_two == steady_seven


async def test_a_header_ask_for_more_datasets_than_one_statement_can_bind(
    session, users
):
    """Naming more datasets than asyncpg's 32,767 parameters still makes the missing
    header, because every id goes in one array bind."""
    dataset, _, _ = await _dataset(session)
    await session.execute(sa.delete(StoredDatasetRounds))
    ids = [dataset, *(uuid4() for _ in range(40_000))]
    assert await stored_dataset_rounds.create_dataset_headers(session, ids) == 1
    assert await _header(session, dataset) is not None
