"""The round registry sweeps only the datasets a change marked."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import (
    _complete_round,
    _digest,
    _member,
    _publication,
    _run,
    _score,
    two_publications,  # noqa: F401  (fixture)
)
from harbor_dataset_test_support import (
    CanonicalFixture,
    dataset_id_for,
    publisher_for_session,
    seed_conflicting_task,
    valid_storage,
    validated_import,
    write_base_fixture,
)
from leaderboard_versions_support import (
    _complete_round as _complete_tasks,
)
from leaderboard_versions_support import (
    _first_alpha_tasks,
    _republish,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from ge_api.db import background
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CompletedRound,
    JobSubmission,
    RoundRegistryMark,
    ScoreRefreshQueue,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.services import completed_rounds as completed_rounds_service
from ge_api.services.completed_rounds import register_completed_rounds
from ge_api.services.evaluation_config import round_identity_digest
from ge_api.services.fork_run_returns import undo_return
from ge_api.services.harbor_dataset_curate import MANIFEST_NAME, write_manifest
from ge_api.services.round_registry_ask import set_round_registry_starter
from ge_api.services.score_projection import (
    QUEUE_COLUMNS,
    project_queued,
    skip_unscored,
)
from ge_api.testing import drain_score_queue, worker_sessions
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

FINISHED = datetime(2026, 9, 20, tzinfo=UTC)


async def _sweep(session: AsyncSession) -> int:
    """Project queued families, as the worker does, then run the round sweep."""
    await drain_score_queue(session)
    return await register_completed_rounds(session)


async def _outcome_digest(session: AsyncSession, trial_id: UUID) -> str | None:
    """The configuration digest the projection stored for *trial_id*."""
    return await session.scalar(
        sa.select(TrialOutcome.evaluation_config_digest).where(
            TrialOutcome.trial_id == trial_id
        )
    )


async def _marked(session: AsyncSession) -> list[UUID]:
    """The datasets that hold a mark, in id order."""
    return list(
        await session.scalars(
            sa.select(RoundRegistryMark.dataset_id)
            .distinct()
            .order_by(RoundRegistryMark.dataset_id)
        )
    )


async def _fork_of(session: AsyncSession, parent: Task) -> Task:
    """A private fork of *parent*, with its runs returned to *parent*'s family."""
    fork = Task(
        org="fork-org",
        name=f"{parent.name}-fork",
        version=1,
        digest=_digest(f"{parent.digest}-fork"),
        archive_digest=_digest(f"{parent.digest}-fork-a"),
        contributor_id=parent.contributor_id,
        title=parent.title,
        domain=parent.domain,
        state=parent.state,
        provenance=parent.provenance,
    )
    fork.visibility = TaskVisibility.PRIVATE
    session.add(fork)
    await session.flush()
    session.add(
        TaskRunReturn(
            fork_task_id=fork.task_id,
            parent_task_id=parent.task_id,
            fork_digest=fork.digest,
            parent_org=parent.org,
            parent_name=parent.name,
            parent_version=parent.version,
        )
    )
    await session.flush()
    return fork


async def test_a_sweep_with_no_marks_reads_no_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Once the marks are consumed a sweep registers nothing and reads no round and no
    trial: its one statement reads the marks."""
    await _complete_round(
        session, two_publications["alpha"], seed="idle", finished_at=FINISHED
    )
    assert await _sweep(session) == 1
    assert await _marked(session) == []
    statements: list[str] = []
    connection = (await session.connection()).sync_connection

    def capture_sql(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        """Keep each statement the sweep sends."""
        statements.append(statement)

    sa.event.listen(connection, "before_cursor_execute", capture_sql)
    try:
        assert await register_completed_rounds(session) == 0
    finally:
        sa.event.remove(connection, "before_cursor_execute", capture_sql)

    assert statements
    assert not [
        sql
        for sql in statements
        if re.search(r"scoped_trials|completed_rounds|eligible", sql)
    ]
    # The re-key runs once per worker start, so no sweep reads a trial.
    assert len(statements) == 1, statements
    assert "round_registry_marks" in statements[0]


async def test_the_start_rekey_moves_a_stale_digest_the_sweep_leaves(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """No sweep moves an old worker's digest; the next worker start moves it to the
    key its document gives, and the family's projection marks its dataset."""
    alpha = two_publications["alpha"]
    [task, *_] = await _first_alpha_tasks(session, alpha)
    trial = await _score(
        session,
        await _run(session, task, status=RunStatus.SUCCEEDED),
        task,
        seed="unmarked",
        config_version="1.0.0",
        finished_at=datetime.now(UTC),
    )
    assert trial.evaluation_config is not None
    expected = round_identity_digest(trial.evaluation_config)
    stale = trial.evaluation_config_digest
    assert stale != expected
    assert await _sweep(session) == 0
    assert (await _outcome_digest(session, trial.trial_id), await _marked(session)) == (
        stale,
        [],
    )

    _read, moved = await completed_rounds_service.rekey_recent_trials(
        worker_sessions(session)
    )

    await session.refresh(trial)
    assert (moved, trial.evaluation_config_digest) == (1, expected)
    # In a worker the re-key's own commit projects the family; here the drain does.
    await drain_score_queue(session)
    assert await _outcome_digest(session, trial.trial_id) == expected
    assert await _marked(session) == [alpha]


async def test_the_start_rekey_reads_and_moves_in_one_short_transaction(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A re-key holds no long transaction (2026-11-27 WAL episodes): lock, clock, a read
    of the day's trials, two updates per moved trial, one commit that projects it."""
    tasks = await _first_alpha_tasks(session, two_publications["alpha"])
    for task, seed in zip(tasks[:2], ("moved-before", "moved-now"), strict=True):
        await _score(
            session,
            await _run(session, task, status=RunStatus.SUCCEEDED),
            task,
            seed=seed,
            config_version="1.0.0",
            finished_at=datetime.now(UTC),
        )
        if seed == "moved-before":
            await completed_rounds_service.rekey_recent_trials(worker_sessions(session))
    statements: list[str] = []
    commits: list[int] = []
    connection = (await session.connection()).sync_connection

    def capture_sql(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        """Keep each statement the re-key sends, past the savepoint it joins under."""
        if not re.match(r"(RELEASE )?SAVEPOINT|ROLLBACK TO", statement):
            statements.append(" ".join(statement.split()))

    def mark_commit(sync_session: Session) -> None:
        """Note how many statements the re-key sent when its own commit begins."""
        if not sync_session.in_nested_transaction():
            commits.append(len(statements))

    sa.event.listen(connection, "before_cursor_execute", capture_sql)
    # Inserted first, so it runs before the projection's `before_commit` listener.
    sa.event.listen(Session, "before_commit", mark_commit, insert=True)
    try:
        counts = await completed_rounds_service.rekey_recent_trials(
            worker_sessions(session)
        )
    finally:
        sa.event.remove(Session, "before_commit", mark_commit)
        sa.event.remove(connection, "before_cursor_execute", capture_sql)

    assert counts == (2, 1)
    assert len(commits) == 1, commits
    sent, projected = statements[: commits[0]], statements[commits[0] :]
    assert [sql.split()[0] for sql in sent] == [
        "SELECT",
        "SELECT",
        "SELECT",
        "UPDATE",
        "UPDATE",
    ], sent
    assert "pg_advisory_xact_lock" in sent[0]
    assert "clock_timestamp" in sent[1]
    assert re.search(r"\bFROM trials\b", sent[2])
    assert [re.search(r"UPDATE (\w+)", sql)[1] for sql in sent[3:]] == [
        "trials",
        "campaigns",
    ]
    # The commit projects the moved trial's family before it ends.
    assert any("FROM score_refresh_queue" in sql for sql in projected), projected


async def test_the_start_rekey_waits_for_a_worker_already_rekeying(
    isolated_engine,
) -> None:
    """Workers a release starts together re-key one at a time, so none updates rows
    another is moving; the second waits on the first's transaction lock."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as holder, isolated_engine.connect() as waiter:
        await holder.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
            {"scope": "round-rekey"},
        )
        await waiter.execute(sa.text("SET lock_timeout = '100ms'"))
        await waiter.commit()
        on_waiter = async_sessionmaker(bind=waiter, expire_on_commit=False)
        with pytest.raises(DBAPIError, match="lock timeout"):
            await completed_rounds_service.rekey_recent_trials(on_waiter)
        await waiter.rollback()
        await holder.commit()

        assert await completed_rounds_service.rekey_recent_trials(on_waiter) == (0, 0)


async def test_a_graded_trial_marks_its_dataset_and_registers_its_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The drain marks the datasets of the family it projected, and only those."""
    # The fixture's publishes queue both families; settle them so only this
    # test's own marks remain.
    await _sweep(session)
    alpha = two_publications["alpha"]
    await _complete_round(session, alpha, seed="graded", finished_at=FINISHED)
    await drain_score_queue(session)

    assert await _marked(session) == [alpha]
    assert await register_completed_rounds(session) == 1

    [stored] = (await session.scalars(sa.select(CompletedRound))).all()
    assert (stored.dataset_id, len(stored.member_trial_ids)) == (alpha, 3)
    assert await _marked(session) == []


async def test_a_dataset_published_over_graded_runs_registers_its_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A dataset whose members queue their families is marked by that drain."""
    old = await _first_alpha_tasks(session, two_publications["alpha"])
    await _complete_tasks(session, old)
    assert await _sweep(session) == 1
    assert await _marked(session) == []

    new, _ = await _republish(session, two_publications["alpha"], changed=2)

    assert await _sweep(session) >= 1
    registered = await session.scalars(
        sa.select(CompletedRound).where(CompletedRound.dataset_id == new)
    )
    assert len(registered.all()) == 1


async def test_a_purged_member_marks_its_dataset_and_ends_the_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A run purged after the sweep queues its family, so the next sweep sees it."""
    alpha = two_publications["alpha"]
    trials = await _complete_round(session, alpha, seed="purge", finished_at=FINISHED)
    assert await _sweep(session) == 1
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trials[0].job_id)
        .values(purged_at=datetime(2026, 10, 1, tzinfo=UTC))
    )

    assert await _sweep(session) == 1

    [stored] = (await session.scalars(sa.select(CompletedRound))).all()
    assert stored.incomplete_since is not None


async def test_a_task_made_private_marks_its_dataset_and_ends_the_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A member task made private after the sweep queues its family, so the next drain
    marks the dataset and the sweep ends the round that task no longer fills."""
    alpha = two_publications["alpha"]
    trials = await _complete_round(session, alpha, seed="private", finished_at=FINISHED)
    assert await _sweep(session) == 1
    assert await _marked(session) == []
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == trials[0].task_id)
        .values(visibility=TaskVisibility.PRIVATE)
    )

    await drain_score_queue(session)
    assert await _marked(session) == [alpha]
    assert await register_completed_rounds(session) == 1

    [stored] = (await session.scalars(sa.select(CompletedRound))).all()
    assert stored.incomplete_since is not None


async def test_a_trial_made_owner_only_marks_its_dataset_and_ends_the_round(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A trial made owner-only after the sweep queues its family, so the next drain
    marks the dataset and the sweep ends the round that trial filled."""
    alpha = two_publications["alpha"]
    trials = await _complete_round(session, alpha, seed="owner", finished_at=FINISHED)
    assert await _sweep(session) == 1
    assert await _marked(session) == []
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trials[0].trial_id)
        .values(owner_only=True)
    )

    await drain_score_queue(session)
    assert await _marked(session) == [alpha]
    assert await register_completed_rounds(session) == 1

    [stored] = (await session.scalars(sa.select(CompletedRound))).all()
    assert stored.incomplete_since is not None


async def test_a_returned_forks_trial_marks_the_dataset_of_its_parent(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A fork's runs count in its parent's family, so its drain marks that dataset."""
    # The fixture's publishes queue both families; settle them so only this
    # test's own marks remain.
    await _sweep(session)
    alpha = two_publications["alpha"]
    [parent, *_] = await _first_alpha_tasks(session, alpha)
    fork = await _fork_of(session, parent)
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(
        session, job, fork, seed="fork", config_version="1.0.0", finished_at=FINISHED
    )

    await drain_score_queue(session)

    assert await _marked(session) == [alpha]


async def test_a_mark_that_lands_during_a_sweep_survives_it(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
    monkeypatch,
) -> None:
    """The sweep deletes the marks it read, so one written meanwhile waits its turn."""
    # The fixture's publishes queue both families; settle them so only this
    # test's own marks remain.
    await _sweep(session)
    alpha = two_publications["alpha"]
    await _complete_round(session, alpha, seed="late", finished_at=FINISHED)
    await drain_score_queue(session)
    original = completed_rounds_service._register_dataset

    async def marks_again(session, dataset_id, task_count):  # noqa: ANN001, ANN202
        """Register the dataset, then mark it as a concurrent drain would."""
        changed = await original(session, dataset_id, task_count)
        session.add(RoundRegistryMark(dataset_id=dataset_id))
        await session.flush()
        return changed

    monkeypatch.setattr(completed_rounds_service, "_register_dataset", marks_again)
    assert await register_completed_rounds(session) == 1

    assert await _marked(session) == [alpha]
    monkeypatch.setattr(completed_rounds_service, "_register_dataset", original)
    assert await register_completed_rounds(session) == 0
    assert await _marked(session) == []


async def test_a_failing_dataset_keeps_its_marks_while_the_others_register(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
    monkeypatch,
) -> None:
    """A dataset that fails keeps its marks for the next sweep, which still raises."""
    first, second = sorted(two_publications.values())
    await _complete_round(session, first, seed="fails", finished_at=FINISHED)
    await _complete_round(session, second, seed="kept", finished_at=FINISHED)
    await session.commit()
    await drain_score_queue(session)
    await session.commit()
    original = completed_rounds_service._register_dataset

    async def failing(session, dataset_id, task_count):  # noqa: ANN001, ANN202
        """Fail the first dataset the sweep reaches."""
        if dataset_id == first:
            raise RuntimeError("dataset failed")
        return await original(session, dataset_id, task_count)

    monkeypatch.setattr(completed_rounds_service, "_register_dataset", failing)
    with pytest.raises(RuntimeError, match="1 dataset"):
        await register_completed_rounds(session)

    assert await _marked(session) == [first]
    stored = (await session.scalars(sa.select(CompletedRound))).all()
    assert [row.dataset_id for row in stored] == [second]


async def test_the_marks_of_a_dataset_with_no_tasks_are_dropped(
    session,
    users,
) -> None:
    """A dataset with nothing pinned has no rounds, so its marks must not stay."""
    empty = await _publication(session, name="empty", seed="e", task_count=0)
    session.add(RoundRegistryMark(dataset_id=empty))
    await session.flush()

    assert await register_completed_rounds(session) == 0

    assert await _marked(session) == []


async def test_the_start_pass_marks_every_dataset(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The worker's start pass recovers a change an older process marked nothing for."""
    # That older process dequeued its families, so no drain is left to write a mark.
    await session.execute(sa.delete(ScoreRefreshQueue))
    assert await _marked(session) == []

    await project_queued(worker_sessions(session))

    assert set(await _marked(session)) == set(two_publications.values())


async def _parent_queued_alone(session: AsyncSession, alpha: UUID) -> None:
    """Return a graded fork run to alpha's first task and sweep, then queue only the
    parent's family as `return_runs` does; the parent holds no run of its own."""
    [parent, *_] = await _first_alpha_tasks(session, alpha)
    fork = await _fork_of(session, parent)
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        fork,
        seed="returned",
        config_version="1.0.0",
        finished_at=FINISHED,
    )
    await _sweep(session)
    assert await _marked(session) == []
    session.add(ScoreRefreshQueue(task_org=parent.org, task_name=parent.name))
    await session.flush()


async def test_a_skipped_parent_family_marks_its_datasets_in_the_drain(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A parent only a returned fork's run fills is dequeued as unscored by the drain,
    which marks the datasets pinning it so the round registers."""
    alpha = two_publications["alpha"]
    await _parent_queued_alone(session, alpha)

    await drain_score_queue(session)

    assert await _marked(session) == [alpha]


async def test_a_skipped_parent_family_marks_its_datasets_in_the_skip(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The start pass's own skip dequeues that parent too, and marks it as the drain
    does."""
    alpha = two_publications["alpha"]
    await _parent_queued_alone(session, alpha)
    queued = (await session.execute(sa.select(*QUEUE_COLUMNS))).all()

    assert await skip_unscored(session, queued) == []

    assert await _marked(session) == [alpha]


async def test_a_withdrawn_return_marks_its_round_incomplete(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A fork's returned run completes alpha's round; undoing the return queues only
    the parent, which the drain skips, and the sweep still ends that round."""
    alpha = two_publications["alpha"]
    [parent, *rest] = await _first_alpha_tasks(session, alpha)
    await _complete_tasks(session, rest, at=FINISHED)
    fork = await _fork_of(session, parent)
    job = await _run(session, fork, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        job,
        fork,
        seed="returned",
        config_version="1.0.0",
        finished_at=FINISHED,
    )
    assert await _sweep(session) == 1
    [stored] = (await session.scalars(sa.select(CompletedRound))).all()
    assert stored.incomplete_since is None

    await undo_return(session, fork.task_id)
    await session.flush()
    assert await _sweep(session) == 1

    await session.refresh(stored)
    assert stored.incomplete_since is not None


async def _membership_checked(session: AsyncSession) -> None:
    """Fire the membership triggers now; the test's rollback would never run them."""
    triggers = (
        "trg_canonical_dataset_membership_tasks, "
        "trg_canonical_dataset_membership_publication"
    )
    await session.execute(sa.text(f"SET CONSTRAINTS {triggers} IMMEDIATE"))
    await session.execute(sa.text(f"SET CONSTRAINTS {triggers} DEFERRED"))


async def _two_pinned_families_queued(
    session: AsyncSession, datasets: dict[str, UUID]
) -> None:
    """Pin (org-a, one) in alpha, (org-b, two) in beta and the crossed (org-a, two) in a
    third dataset; settle the marks, then queue the first two families."""
    third = await _publication(session, name="gamma", seed="g", task_count=1)
    await _member(session, third, ordinal=0, seed="g")
    pins = [
        (datasets["alpha"], "org-a", "one"),
        (datasets["beta"], "org-b", "two"),
        (third, "org-a", "two"),
    ]
    for dataset_id, org, name in pins:
        [task, *_] = await _first_alpha_tasks(session, dataset_id)
        task.org, task.name = org, name
        # The publisher writes a member's harbor_name as its task's org/name and a
        # bundle_path ending in that name; the import validator refuses any other pair.
        # Review finding shown invalid (2026-11-27): the membership trigger requires
        # ordinals 0..n-1, so the first task by ordinal is the member at ordinal 0.
        # Review finding shown invalid (2026-11-27): the sweep and the skip and
        # drain marks read neither column, so no test fails before this fix, and
        # asserting the value just set would be tautological (Tests rule 8).
        member = await session.get(CanonicalDatasetTask, (dataset_id, 0))
        assert member is not None
        member.harbor_name = f"{org}/{name}"
        member.bundle_path = f"tasks/{name}"
    await session.flush()
    await _membership_checked(session)
    await _sweep(session)
    assert await _marked(session) == []
    for _, org, name in pins[:2]:
        session.add(ScoreRefreshQueue(task_org=org, task_name=name))
    await session.flush()


async def test_two_skipped_families_mark_both_their_datasets_in_the_drain(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The drain skips two unscored families together and marks the dataset of each, not
    the one that pins their crossed pair."""
    await _two_pinned_families_queued(session, two_publications)

    await drain_score_queue(session)

    assert set(await _marked(session)) == set(two_publications.values())


async def test_two_skipped_families_mark_both_their_datasets_in_the_skip(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The start pass's skip takes the same two families and marks the same datasets,
    not the one that pins their crossed pair."""
    await _two_pinned_families_queued(session, two_publications)
    queued = (await session.execute(sa.select(*QUEUE_COLUMNS))).all()

    assert await skip_unscored(session, queued) == []

    assert set(await _marked(session)) == set(two_publications.values())


def _next_release(root: Path) -> CanonicalFixture:
    """The base dataset at version 1.0.1: the same task bytes under a new manifest."""
    write_base_fixture(root)
    document = json.loads((root / MANIFEST_NAME).read_bytes())
    document["dataset"]["version"] = "1.0.1"
    return CanonicalFixture(root=root, manifest_digest=write_manifest(root, document))


async def test_a_release_over_reused_task_rows_registers_its_round(
    session,
    users,
    tmp_path: Path,
) -> None:
    """A release that reuses task rows no run is on queues nothing, so its publish marks
    it; the run on the task's older version then completes the release's round."""
    admin = users["admin"]
    first = await validated_import(
        write_base_fixture(tmp_path / "first"), tmp_path / "keep-first"
    )
    await seed_conflicting_task(session, admin, first, "bundle_digest")
    org, _, name = first.tasks[0].record.harbor_name.partition("/")
    older = await session.scalar(
        sa.select(Task).where(Task.org == org, Task.name == name, Task.version == 1)
    )
    assert older is not None
    older.visibility = TaskVisibility.BENCHMARK
    job = await _run(session, older, status=RunStatus.SUCCEEDED)
    await _score(
        session, job, older, seed="older", config_version="1.0.0", finished_at=FINISHED
    )
    publisher = publisher_for_session(session, admin, storage=valid_storage())
    assert (await publisher.publish(first)).status == "accepted"
    assert await _sweep(session) == 1
    second = await validated_import(
        _next_release(tmp_path / "second"), tmp_path / "keep-second"
    )
    report = await publisher.publish(second)
    assert report.status == "accepted"
    release = await dataset_id_for(session, report.dataset_identity)

    assert await _sweep(session) == 1

    [stored] = (
        await session.scalars(
            sa.select(CompletedRound).where(CompletedRound.dataset_id == release)
        )
    ).all()
    assert len(stored.member_trial_ids) == 1


async def test_a_release_over_reused_task_rows_asks_for_the_pass_that_registers_it(
    session,
    users,
    tmp_path: Path,
) -> None:
    """With no family queued, only the publish's own mark can ask, and since no row
    fires, only the pass that ask starts registers the release's round."""
    admin = users["admin"]
    first = await validated_import(
        write_base_fixture(tmp_path / "first"), tmp_path / "keep-first"
    )
    await seed_conflicting_task(session, admin, first, "bundle_digest")
    org, _, name = first.tasks[0].record.harbor_name.partition("/")
    older = await session.scalar(
        sa.select(Task).where(Task.org == org, Task.name == name, Task.version == 1)
    )
    assert older is not None
    older.visibility = TaskVisibility.BENCHMARK
    job = await _run(session, older, status=RunStatus.SUCCEEDED)
    await _score(
        session, job, older, seed="older", config_version="1.0.0", finished_at=FINISHED
    )
    publisher = publisher_for_session(session, admin, storage=valid_storage())
    assert (await publisher.publish(first)).status == "accepted"
    assert await _sweep(session) == 1
    # With no starter set, this commit clears the first release's ask without a pass.
    await session.commit()
    second = await validated_import(
        _next_release(tmp_path / "second"), tmp_path / "keep-second"
    )
    passes: list[int] = []

    async def registry_pass() -> None:
        """Run the pass the registry workflow runs for an ask."""
        passes.append(await register_completed_rounds(session))

    set_round_registry_starter(registry_pass)
    try:
        report = await publisher.publish(second)
        assert report.status == "accepted"
        await session.commit()
        await background.drain_beside()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    release = await dataset_id_for(session, report.dataset_identity)

    registered = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CompletedRound)
        .where(CompletedRound.dataset_id == release)
    )
    assert registered == 1
    assert passes == [1]


async def test_a_sweep_deletes_more_marks_than_one_statement_can_bind(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A dataset with 32,768 marks, one past asyncpg's bind limit, still clears them."""
    alpha = two_publications["alpha"]
    await session.execute(
        sa.insert(RoundRegistryMark).from_select(
            ["dataset_id"],
            sa.select(sa.literal(alpha, sa.Uuid)).select_from(
                sa.func.generate_series(1, 32_768).alias("marks")
            ),
        )
    )
    await session.commit()

    await register_completed_rounds(session)

    assert await _marked(session) == []
