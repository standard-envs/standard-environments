"""A dataset's stored rounds: a build writes what the live board answers, and its header
names every trial the rows depend on."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import (
    CURATOR,
    READER,
    _member,
    _publication,
    _run,
    _score,
    two_publications,  # noqa: F401  (fixture)
)
from leaderboard_versions_support import _complete_round, _first_alpha_tasks, _republish
from owned_run_deletion_feedback_support import stop_tasks
from round_lineage_root_support import _lineages
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    AnalyzeBoardPart,
    CanonicalDatasetTask,
    JobSubmission,
    StoredDatasetRoundRow,
    StoredDatasetRounds,
    Task,
    Trial,
    User,
)
from ge_api.services import stored_dataset_rounds
from ge_api.services.analyze_parts import CountedBy
from ge_api.services.dataset_leaderboard import (
    DatasetLeaderboard,
    dataset_leaderboard,
    progress_read,
    round_row,
)
from ge_api.services.effective_effort import (
    DEFAULT_EFFORT_LABEL,
    observed_efforts,
    record_observed_efforts,
)
from ge_api.services.evaluation_config import PROVIDER_DEFAULT, round_identity_digest
from ge_api.services.stored_dataset_rounds import (
    build_dataset_rounds,
    dataset_rounds_for_store,
    stored_round,
    with_names,
)
from ge_api.services.task_access import visible_to
from ge_api.testing import drain_score_queue
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

REVIEWER = "dev-reviewer"
STARTED = datetime(2026, 11, 18, tzinfo=UTC)


async def _ranked(session: AsyncSession) -> SimpleNamespace:
    """A four-task dataset: two configurations with a complete round each, the first
    with a second round over two tasks, and a third that ran one task."""
    dataset = await _publication(session, name="stored", seed="stored", task_count=4)
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="stored")
        for ordinal in range(4)
    ]
    plan = (
        ("1.0.0", (0, 1, 2, 3), READER, 0.75),
        ("1.0.0", (1, 3), READER, 0.5),
        ("2.0.0", (0, 1, 2, 3), REVIEWER, 0.5),
        ("3.0.0", (2,), READER, 1.0),
    )
    for index, (version, covered, submitter, value) in enumerate(plan):
        for position in covered:
            job = await _run(
                session,
                tasks[position],
                status=RunStatus.SUCCEEDED,
                submitted_by=submitter,
            )
            await _score(
                session,
                job,
                tasks[position],
                seed=f"stored-{index}-{position}",
                config_version=version,
                value=value,
                finished_at=STARTED + timedelta(minutes=10 * index + position),
                cost_usd=0.01 * (position + 1),
                include_runtime=True,
            )
    await drain_score_queue(session)
    return SimpleNamespace(dataset=dataset, tasks=tasks)


async def _stored_board(
    session: AsyncSession,
    principal: Principal | None,
    dataset_id: UUID,
    *,
    limit: int = 20,
    offset: int = 0,
    incomplete_offset: int = 0,
    missing_limit: int = 20,
    missing_offset: int = 0,
) -> DatasetLeaderboard:
    """The board the stored rows answer, in the order, pages and assemblers a read of
    them would use, a gap's name and version read from the ordinal the row holds."""
    header = await session.get(StoredDatasetRounds, dataset_id)
    assert header is not None and header.task_count is not None
    table = StoredDatasetRoundRow
    mine = table.dataset_id == dataset_id
    ranked = list(
        await session.scalars(
            sa.select(table)
            .where(mine, table.complete)
            .order_by(
                table.score.desc(),
                table.completed_at.desc(),
                table.config_digest,
                table.round_pool,
                table.round_number,
            )
            .limit(limit)
            .offset(offset)
        )
    )
    nearest = list(
        await session.scalars(
            sa.select(table)
            .where(mine, ~table.complete)
            .order_by(
                table.covered_tasks.desc(),
                table.round_number,
                table.completed_at.desc(),
                table.config_digest,
                table.round_pool,
            )
            .limit(1)
            .offset(incomplete_offset)
        )
    )
    total = await session.scalar(sa.select(sa.func.count()).where(mine, table.complete))
    incomplete_total = await session.scalar(
        sa.select(sa.func.count()).where(mine, ~table.complete)
    )
    rounds = await with_names(
        session, [stored_round(row) for row in [*ranked, *nearest]]
    )
    observed = await observed_efforts(
        session, {round_["config_digest"] for round_ in rounds}
    )
    rows = [
        round_row(round_, task_count=header.task_count, observed=observed)
        for round_ in rounds[: len(ranked)]
    ]
    progress = None
    if nearest:
        gaps = (
            await session.execute(
                sa.select(
                    CanonicalDatasetTask.task_id,
                    CanonicalDatasetTask.harbor_name.label("name"),
                    Task.version.label("task_version"),
                )
                .join(
                    Task,
                    sa.and_(
                        Task.task_id == CanonicalDatasetTask.task_id,
                        Task.digest == CanonicalDatasetTask.task_digest,
                    ),
                )
                .where(
                    CanonicalDatasetTask.dataset_id == dataset_id,
                    CanonicalDatasetTask.ordinal.in_(nearest[0].missing_ordinals or []),
                    visible_to(principal),
                )
                .order_by(CanonicalDatasetTask.ordinal)
                .limit(missing_limit)
                .offset(missing_offset)
            )
        ).mappings()
        progress = progress_read(
            {**rounds[-1], "missing_tasks": [dict(gap) for gap in gaps]},
            task_count=header.task_count,
            observed=observed,
            missing_limit=missing_limit,
            missing_offset=missing_offset,
        )
    return DatasetLeaderboard(
        rows, total or 0, header.task_count, progress, incomplete_total or 0
    )


def _shown(board: DatasetLeaderboard) -> dict[str, Any]:
    """What a page shows of *board*: its rows and nearest round without registry ids."""
    return {
        "rows": [
            row.model_dump(mode="json", exclude={"round_id", "latest_analysis_id"})
            for row in board.rows
        ],
        "nearest": (
            board.nearest_incomplete_round.model_dump(mode="json")
            if board.nearest_incomplete_round
            else None
        ),
        "counts": (board.total, board.task_count, board.incomplete_round_total),
    }


async def _live_board(
    session: AsyncSession, principal: Principal | None, dataset_id: UUID, **window: int
) -> DatasetLeaderboard:
    """The live board over the same windows `_stored_board` reads."""
    return await dataset_leaderboard(
        session,
        principal,
        dataset_id,
        limit=window.get("limit", 20),
        offset=window.get("offset", 0),
        incomplete_offset=window.get("incomplete_offset", 0),
        missing_limit=window.get("missing_limit", 20),
        missing_offset=window.get("missing_offset", 0),
    )


@pytest.mark.parametrize("signed_in", [False, True])
@pytest.mark.parametrize(
    "window",
    [
        {},
        {"limit": 1, "offset": 1},
        {"incomplete_offset": 1},
        {"missing_limit": 1, "missing_offset": 1},
        {"offset": 5},
    ],
)
async def test_stored_rows_equal_the_live_board(
    session, users, signed_in: bool, window: dict[str, int]
) -> None:
    """The rows a build stores, read back, answer as the live board does: the same
    ranked rounds, the same nearest incomplete round and the same counts."""
    fixture = await _ranked(session)
    principal = Principal(user_id=READER, role=Role.CONTRIBUTOR) if signed_in else None

    await build_dataset_rounds(session, fixture.dataset)
    live = await _live_board(session, principal, fixture.dataset, **window)
    stored = await _stored_board(session, principal, fixture.dataset, **window)

    assert live.rows or live.nearest_incomplete_round, "the fixture shows nothing"
    assert _shown(stored) == _shown(live)


async def test_the_build_stores_every_offered_round_once(session, users) -> None:
    """Complete and incomplete rounds each get a row under their full round key."""
    fixture = await _ranked(session)

    built = await build_dataset_rounds(session, fixture.dataset)
    stored = (
        await session.execute(
            sa.select(
                StoredDatasetRoundRow.config_digest,
                StoredDatasetRoundRow.round_number,
                StoredDatasetRoundRow.complete,
                StoredDatasetRoundRow.covered_tasks,
                StoredDatasetRoundRow.missing_ordinals,
            ).where(StoredDatasetRoundRow.dataset_id == fixture.dataset)
        )
    ).all()

    assert len(built.rounds) == len(stored) == 4
    assert sorted((row.complete, row.covered_tasks) for row in stored) == [
        (False, 1),
        (False, 2),
        (True, 4),
        (True, 4),
    ]
    by_cover = {row.covered_tasks: row for row in stored if not row.complete}
    assert by_cover[2].missing_ordinals == [0, 2]
    assert by_cover[1].missing_ordinals == [0, 1, 3]
    assert all(row.missing_ordinals is None for row in stored if row.complete)


async def test_a_rebuild_replaces_the_rows_and_keeps_the_board_id(
    session, users
) -> None:
    """A second build leaves one header with its first board id, whose rows follow the
    newest scores, and dropping the header drops the parts under its board id."""
    fixture = await _ranked(session)
    await build_dataset_rounds(session, fixture.dataset)
    header = await session.get(StoredDatasetRounds, fixture.dataset)
    assert header is not None
    first = header.board_id
    session.add(
        AnalyzeBoardPart(board_id=first, part="leaderboard", digest="x", content={})
    )
    await session.flush()

    job = await _run(session, fixture.tasks[2], status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        fixture.tasks[2],
        seed="stored-rebuild",
        config_version="3.0.0",
        finished_at=STARTED + timedelta(hours=2),
    )
    await drain_score_queue(session)
    await build_dataset_rounds(session, fixture.dataset)
    await session.refresh(header)
    rows = await session.scalar(
        sa.select(sa.func.count()).where(
            StoredDatasetRoundRow.dataset_id == fixture.dataset
        )
    )

    assert header.board_id == first
    assert rows == 5
    await session.execute(
        sa.delete(StoredDatasetRounds).where(
            StoredDatasetRounds.dataset_id == fixture.dataset
        )
    )
    assert not await session.scalar(
        sa.select(sa.func.count()).where(AnalyzeBoardPart.board_id == first)
    )


async def test_the_hidden_member_still_counts(session, users) -> None:
    """A round over the public members of a dataset with a hidden pinned one is not
    complete and not offered, in the header's member count as on the live board."""
    dataset = await _publication(session, name="hidden", seed="hidden", task_count=4)
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="hidden")
        for ordinal in range(3)
    ]
    tasks.append(
        await _member(
            session,
            dataset,
            ordinal=3,
            seed="hidden",
            contributor_id=READER,
            visibility=TaskVisibility.PRIVATE,
            provenance=TaskProvenance.CONTRIBUTED,
        )
    )
    for task in tasks[:3]:
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session, job, task, seed=f"hidden-{task.name}", config_version="1.0.0"
        )
    await drain_score_queue(session)

    built = await build_dataset_rounds(session, dataset)
    live = await _live_board(session, None, dataset)
    header = await session.get(StoredDatasetRounds, dataset)

    assert header is not None
    assert header.task_count == live.task_count == 4
    assert header.task_ids == [task.task_id for task in tasks]
    assert built.rounds == []
    assert live.rows == [] and live.nearest_incomplete_round is None


async def test_the_header_lists_the_trials_of_an_older_version(
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A trial of an older task version is a row the numbering depends on whether or
    not it is the version a round shows, so the header holds it beside the newer one."""
    alpha = two_publications["alpha"]
    older_tasks = await _first_alpha_tasks(session, alpha)
    await _complete_round(session, older_tasks)
    republished, pinned = await _republish(session, alpha, changed=2)
    job = await _run(session, pinned[2], status=RunStatus.SUCCEEDED)
    newer = await _score(session, job, pinned[2], seed="newer", config_version="1.0.0")
    await drain_score_queue(session)
    older = await session.scalar(
        sa.select(Trial.trial_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(JobSubmission.task_id == older_tasks[2].task_id)
    )

    await build_dataset_rounds(session, republished)
    header = await session.get(StoredDatasetRounds, republished)

    assert header is not None
    assert {older, newer.trial_id} <= set(header.trial_ids)
    assert header.trial_ids == sorted(header.trial_ids)


async def test_the_header_lists_a_regrade_with_its_root(session, users) -> None:
    """A regrade counts only while its lineage root is in scope, so both are held."""
    lineages = await _lineages(session)

    await build_dataset_rounds(session, lineages.dataset)
    header = await session.get(StoredDatasetRounds, lineages.dataset)

    assert header is not None
    assert set(header.trial_ids) == {
        lineages.plain.trial_id,
        lineages.root.trial_id,
        lineages.regrade.trial_id,
    }


async def test_the_header_answers_the_generic_stored_trial_lookup(
    session, users
) -> None:
    """`CountedBy.stored_on` finds the dataset whose header holds a changed trial and no
    other, with no column the header lacks."""
    fixture = await _ranked(session)
    other = await _publication(session, name="other", seed="other", task_count=1)
    other_task = await _member(session, other, ordinal=0, seed="other")
    other_job = await _run(session, other_task, status=RunStatus.SUCCEEDED)
    await _score(session, other_job, other_task, seed="other", config_version="1.0.0")
    await drain_score_queue(session)
    await build_dataset_rounds(session, fixture.dataset)
    await build_dataset_rounds(session, other)
    header = await session.get(StoredDatasetRounds, fixture.dataset)
    assert header is not None
    stored_job = await session.scalar(
        sa.select(Trial.job_id).where(Trial.trial_id == header.trial_ids[0])
    )
    assert stored_job is not None

    async def found(job_id: UUID) -> list[UUID]:
        """The datasets whose header holds a trial of *job_id*."""
        match = await CountedBy([job_id]).stored_on(session, StoredDatasetRounds)
        return list(
            await session.scalars(
                sa.select(StoredDatasetRounds.dataset_id).where(match)
            )
        )

    assert await found(stored_job) == [fixture.dataset]
    assert await found(other_job.job_id) == [other]


async def test_the_build_scores_in_one_statement(session, users) -> None:
    """One statement reads the dataset's trials: scoring, shares, gaps and the
    dependency arrays share one pass over the numbered trials."""
    fixture = await _ranked(session)
    connection = await session.connection()
    sent: list[str] = []

    def capture(_conn, _cursor, text, _parameters, _context, _many) -> None:
        """Keep each statement's text."""
        sent.append(text)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        built = await dataset_rounds_for_store(session, fixture.dataset)
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    scoring = [text for text in sent if "numbered_stored_trials" in text]
    assert len(scoring) == 1, sent
    assert scoring[0].count("scoped_trials AS") == 1
    assert len(built.rounds) == 4


async def test_observed_effort_is_read_live(session, users) -> None:
    """A level logged after a build shows on the stored row without a rebuild, since the
    row stores the request and the read applies the levels logged by then."""
    dataset = await _publication(session, name="effort", seed="effort", task_count=2)
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="effort")
        for ordinal in range(2)
    ]
    digest = None
    for task in tasks:
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        trial = await _score(
            session, job, task, seed=f"effort-{task.name}", config_version="1.0.0"
        )
        document = {**trial.evaluation_config, "reasoning_effort": PROVIDER_DEFAULT}
        trial.evaluation_config = document
        trial.evaluation_config_digest = digest = round_identity_digest(document)
    await session.flush()
    await drain_score_queue(session)
    await build_dataset_rounds(session, dataset)
    assert digest is not None

    async def effort() -> str:
        """The effort the stored row shows now."""
        board = await _stored_board(session, None, dataset)
        return board.rows[0].configuration.effective_reasoning_effort

    before = await effort()
    stored_before = await session.scalar(
        sa.select(StoredDatasetRoundRow.payload).where(
            StoredDatasetRoundRow.dataset_id == dataset
        )
    )
    await record_observed_efforts(session, digest, ("medium",))
    after = await effort()
    live = await _live_board(session, None, dataset)

    assert (before, after) == (DEFAULT_EFFORT_LABEL, "medium")
    assert live.rows[0].configuration.effective_reasoning_effort == "medium"
    assert stored_before == await session.scalar(
        sa.select(StoredDatasetRoundRow.payload).where(
            StoredDatasetRoundRow.dataset_id == dataset
        )
    )


async def test_an_empty_dataset_answers_after_one_statement(session, users) -> None:
    """A dataset with no members returns the empty board after the one statement that
    finds it has none, with no score-state read and no scoring statement."""
    empty = await _publication(session, name="empty", seed="empty", task_count=0)
    connection = await session.connection()
    sent: list[str] = []

    def capture(_conn, _cursor, text, _parameters, _context, _many) -> None:
        """Keep each statement's text."""
        sent.append(text)

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        board = await dataset_leaderboard(
            session,
            None,
            empty,
            limit=20,
            offset=0,
            incomplete_offset=0,
            missing_limit=20,
            missing_offset=0,
        )
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)

    assert board == DatasetLeaderboard([], 0, 0, None)
    assert len(sent) == 1, sent


async def test_the_header_and_rows_come_from_one_snapshot(session, users) -> None:
    """A member removed right after the build's first statement changes neither side:
    the header lists the members the rows were scored against."""
    fixture = await _ranked(session)
    connection = await session.connection()
    fired: list[bool] = []

    def drop_a_member(conn, _cursor, text, _parameters, _context, _many) -> None:
        """After the scoring statement, drop the last member in the same transaction."""
        if fired or "numbered_stored_trials" not in text:
            return
        fired.append(True)
        conn.execute(
            sa.delete(CanonicalDatasetTask).where(
                CanonicalDatasetTask.dataset_id == fixture.dataset,
                CanonicalDatasetTask.ordinal == 3,
            )
        )

    sa.event.listen(connection.sync_connection, "after_cursor_execute", drop_a_member)
    try:
        await build_dataset_rounds(session, fixture.dataset)
    finally:
        sa.event.remove(
            connection.sync_connection, "after_cursor_execute", drop_a_member
        )

    header = await session.get(StoredDatasetRounds, fixture.dataset)
    rows = list(
        await session.scalars(
            sa.select(StoredDatasetRoundRow).where(
                StoredDatasetRoundRow.dataset_id == fixture.dataset,
                ~StoredDatasetRoundRow.complete,
            )
        )
    )
    assert fired and header is not None and rows
    assert {row.covered_tasks + len(row.missing_ordinals or []) for row in rows} == {
        header.task_count
    }


@pytest.mark.parametrize("seeded", [False, True], ids=["new header", "existing header"])
async def test_a_second_build_scores_after_the_first_commits(
    isolated_engine, monkeypatch, seeded: bool
) -> None:
    """A build that scored before another committed does not overwrite it: the second
    is refused while the first holds the header, then reads what the first wrote."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )
    async with factory() as seeding:
        seeding.add_all(
            User(user_id=user_id, role=Role.CONTRIBUTOR)
            for user_id in (READER, REVIEWER, CURATOR)
        )
        await seeding.flush()
        fixture = await _ranked(seeding)
        # A deferred check wants each app identity bound to a component at commit.
        await seeding.execute(
            sa.update(CanonicalDatasetTask)
            .where(CanonicalDatasetTask.dataset_id == fixture.dataset)
            .values(app_identities=[])
        )
        if seeded:
            await build_dataset_rounds(seeding, fixture.dataset)
        else:
            # The drain's rebuild made the header; drop it for a first insert.
            await seeding.execute(
                sa.delete(StoredDatasetRounds).where(
                    StoredDatasetRounds.dataset_id == fixture.dataset
                )
            )
        headers = await seeding.scalar(
            sa.select(sa.func.count()).where(
                StoredDatasetRounds.dataset_id == fixture.dataset
            )
        )
        assert headers == (1 if seeded else 0)
        await seeding.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[UUID] = []
    stale: list[int] = []
    original = stored_dataset_rounds.dataset_rounds_for_store

    async def paused_after_scoring(session, dataset_id):
        """Hold the first build between its scoring and its writes."""
        first = not calls
        calls.append(dataset_id)
        built = await original(session, dataset_id)
        if first:
            stale.append(len(built.rounds))
            entered.set()
            await release.wait()
        return built

    async def build(session) -> None:
        """One build, committed."""
        await build_dataset_rounds(session, fixture.dataset)
        await session.commit()

    monkeypatch.setattr(
        stored_dataset_rounds, "dataset_rounds_for_store", paused_after_scoring
    )

    async def write(session) -> None:
        """One new score, drained and committed; its header mark waits behind a first
        build's uncommitted header insert."""
        job = await _run(session, fixture.tasks[0], status=RunStatus.SUCCEEDED)
        await _score(
            session,
            job,
            fixture.tasks[0],
            seed="stored-race",
            config_version="4.0.0",
            finished_at=STARTED + timedelta(hours=2),
        )
        # The drain's own rebuild would queue behind the paused build's header lock.
        await drain_score_queue(session, rebuild=False)
        await session.commit()

    async with factory() as first, factory() as second, factory() as writer:
        tasks = [asyncio.create_task(build(first))]
        try:
            await asyncio.wait_for(entered.wait(), 10)
            tasks.append(asyncio.create_task(write(writer)))
            if seeded:
                # A header's mark only reads it: the score commits before the refusal.
                await asyncio.wait_for(tasks[-1], 10)
            # The database's one-shot deadline proves the wait: a build that needs the
            # header while the first holds it is refused (55P03), none that skips it.
            await second.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(DBAPIError) as refused:
                await asyncio.wait_for(build(second), 10)
            assert getattr(refused.value.orig, "sqlstate", None) == "55P03"
            await second.rollback()
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await asyncio.wait_for(build(second), 10)
        finally:
            release.set()
            await stop_tasks(tasks)
    async with factory() as reading:
        rows = await reading.scalar(
            sa.select(sa.func.count()).where(
                StoredDatasetRoundRow.dataset_id == fixture.dataset
            )
        )
        fresh = await original(reading, fixture.dataset)

    assert len(fresh.rounds) == stale[0] + 1
    assert rows == len(fresh.rounds)


async def test_an_unattributed_run_is_stored_as_imported(session, users) -> None:
    """A run with no submitter is stored as a share with no user and reads back as
    "Imported" beside the named contributor, as the live board shows it."""
    dataset = await _publication(
        session, name="imported", seed="imported", task_count=3
    )
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="imported")
        for ordinal in range(3)
    ]
    for position, submitter in enumerate((READER, READER, None)):
        job = await _run(
            session,
            tasks[position],
            status=RunStatus.SUCCEEDED,
            submitted_by=submitter,
        )
        await _score(
            session,
            job,
            tasks[position],
            seed=f"imported-{position}",
            config_version="1.0.0",
            value=0.5,
            finished_at=STARTED + timedelta(minutes=position),
        )
    await drain_score_queue(session)

    await build_dataset_rounds(session, dataset)
    payload = await session.scalar(
        sa.select(StoredDatasetRoundRow.payload).where(
            StoredDatasetRoundRow.dataset_id == dataset
        )
    )
    live = await _live_board(session, None, dataset)
    stored = await _stored_board(session, None, dataset)

    assert payload is not None
    assert sorted(payload["contributors"], key=lambda share: share["attributed"]) == [
        {"user_id": None, "attributed": False, "task_count": 1},
        {"user_id": READER, "attributed": True, "task_count": 2},
    ]
    shown = [share.model_dump() for share in stored.rows[0].contributors]
    assert {"name": "Imported", "task_count": 1} in shown
    assert _shown(stored) == _shown(live)


async def test_a_listed_gap_is_where_a_visitor_differs(session, users) -> None:
    """A round missing a listed, accepted task matches the live board for a signed-in
    reader; a visitor's live board drops it, and the stored rows still offer it."""
    dataset = await _publication(session, name="listed", seed="listed", task_count=3)
    tasks = [
        await _member(session, dataset, ordinal=ordinal, seed="listed")
        for ordinal in range(2)
    ]
    listed = await _member(
        session,
        dataset,
        ordinal=2,
        seed="listed",
        contributor_id=READER,
        visibility=TaskVisibility.LISTED,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    listed.state = ReviewState.ACCEPTED
    await session.flush()
    for task in tasks:
        job = await _run(session, task, status=RunStatus.SUCCEEDED)
        await _score(
            session, job, task, seed=f"listed-{task.name}", config_version="1.0.0"
        )
    await drain_score_queue(session)
    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)

    await build_dataset_rounds(session, dataset)
    live = await _live_board(session, reader, dataset)
    stored = await _stored_board(session, reader, dataset)
    visitor_live = await _live_board(session, None, dataset)
    visitor_stored = await _stored_board(session, None, dataset)

    assert live.nearest_incomplete_round is not None
    assert [gap.task_id for gap in live.nearest_incomplete_round.missing_tasks] == [
        listed.task_id
    ]
    assert _shown(stored) == _shown(live)
    assert visitor_live.nearest_incomplete_round is None
    assert visitor_live.incomplete_round_total == 0
    assert visitor_stored.incomplete_round_total == 1
    assert visitor_stored.nearest_incomplete_round is not None
    assert visitor_stored.nearest_incomplete_round.missing_tasks == []


async def test_names_are_not_read_when_no_share_has_a_user(session) -> None:
    """A page whose shares name no user issues no statement and still carries a null
    display name on each share."""
    rounds: list[dict[str, Any]] = [
        {"contributors": [{"user_id": None, "attributed": 1.0}]},
        {"contributors": []},
    ]
    connection = (await session.connection()).sync_connection
    seen: list[str] = []

    def count(conn, cursor, statement, *args) -> None:  # noqa: ANN001
        """Record each statement the call issues."""
        seen.append(statement)

    sa.event.listen(connection, "before_cursor_execute", count)
    try:
        named = await with_names(session, rounds)
    finally:
        sa.event.remove(connection, "before_cursor_execute", count)

    assert seen == []
    assert named[0]["contributors"] == [
        {"user_id": None, "attributed": 1.0, "display_name": None}
    ]
    assert named[1]["contributors"] == []


async def test_names_are_read_for_more_contributors_than_one_statement_can_bind(
    session,
) -> None:
    """More contributor ids than asyncpg's 32,767 parameters still name the one user
    that exists, as the ids go in one array bind."""
    session.add(User(user_id="named", role=Role.CONTRIBUTOR, display_name="Ada"))
    await session.flush()
    ids = ["named", *(f"ghost-{i}" for i in range(40_000))]
    rounds: list[dict[str, Any]] = [
        {"contributors": [{"user_id": user_id, "attributed": 1.0} for user_id in ids]}
    ]
    shares = (await with_names(session, rounds))[0]["contributors"]
    names = {share["user_id"]: share["display_name"] for share in shares}
    assert names["named"] == "Ada"
    assert names["ghost-7"] is None
