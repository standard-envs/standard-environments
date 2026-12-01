"""A write to what a dataset leaderboard reads at request time wakes the pages that
show it, once, and no other dataset's page."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import _member, _publication, _report, _run, _score
from harbor_dataset_test_support import insert_reviewed_binding_for
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_analysis_deletion_api import _confirm, _preview, run_files  # noqa: F401
from test_analyze_board_public import _group
from test_effective_effort import _claude_result
from test_live_changes import _heard, _sent
from test_payload_key_writers import SUMMARY as RETAINED
from test_plugin_results import REPORT, _file, _stored
from test_reasoning_effort_backfill import CLAUDE_SESSION, _log, _resolver
from test_run_ends import _slot

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    Analysis,
    AnalyzeDatasetStats,
    CompletedRound,
    Job,
    JobSubmission,
    RoundRegistryMark,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    ScoreRefreshQueue,
    StoredDatasetRounds,
    Task,
    Trial,
    TrialOutcome,
    User,
)
from ge_api.db.tables.identity import Identity
from ge_api.services import (
    reasoning_effort_backfill,
    results,
    score_drain,
    score_projection,
)
from ge_api.services.analyses import place_round
from ge_api.services.analyze_parts import SCORE, marks_of
from ge_api.services.analyze_rebuild import rebuild_all_marked
from ge_api.services.analyze_stats import backfill_dataset_headers
from ge_api.services.completed_rounds import (
    register_completed_rounds,
    rekey_recent_trials,
)
from ge_api.services.dataset_leaderboard import dataset_leaderboard
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    round_identity_digest,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.reasoning_effort_backfill import backfill_reasoning_efforts
from ge_api.services.stored_dataset_rounds import build_dataset_rounds
from ge_api.services.workos_users import WorkOSUser
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.market import CredentialSource
from ge_core.plugin_exec import PluginResult
from ge_core.ports.runner import RunStatus

#: The account that ran the dataset each test writes to, and the other dataset's.
SHOWN, OTHER = "dev-contributor", "dev-reviewer"


@pytest.fixture
async def session(isolated_engine) -> AsyncIterator[AsyncSession]:
    """Real commits on a database of its own: a wake is sent only at a commit."""
    async with AsyncSession(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    ) as db:
        yield db


async def _board(
    session: AsyncSession, name: str, owner: str, version: str
) -> SimpleNamespace:
    """A one-task dataset holding one complete run by *owner*."""
    dataset = await _publication(session, name=name, seed=name, task_count=1)
    task = await _member(session, dataset, ordinal=0, seed=name)
    # A real commit refuses an app identity that no component of its dataset binds.
    await insert_reviewed_binding_for(session, "dev-admin", dataset, f"app-{name}")
    job = await _run(session, task, status=RunStatus.SUCCEEDED, submitted_by=owner)
    trial = await _score(session, job, task, seed=name, config_version=version)
    return SimpleNamespace(id=dataset, trial=trial, subject=f"leaderboard:{dataset}")


async def _deliver(
    session: AsyncSession,
    trial_id: UUID,
    *,
    efforts: tuple[str, ...],
    reward_errors: dict[str, dict[str, str]] | None = None,
) -> results.IngestSummary:
    """Ingest a one-trial job of a default-effort configuration, as the worker does."""
    job_id = uuid4()
    job = JobSubmission(job_id=job_id, submitted_by="dev-admin", harbor_job_config={})
    session.add(job)
    await session.flush()
    result = _claude_result(trial_id)
    evidence = results._TrialEvidence(
        authority="host_attested",
        reasoning_efforts=efforts,
        reward_errors=reward_errors,
    )
    return await results.ingest_job_result(
        session,
        job_id,
        {"id": str(uuid4()), "trial_results": [result]},
        submitted_by="dev-admin",
        credential_source=CredentialSource.BYO_API_KEY,
        _trial_candidates=[results._TrialCandidate(result, evidence)],
    )


async def _ingest_job(session: AsyncSession, *, efforts: tuple[str, ...]) -> Trial:
    """Ingest such a job and return its stored trial."""
    trial_id = uuid4()
    await _deliver(session, trial_id, efforts=efforts)
    trial = await session.get(Trial, trial_id)
    assert trial is not None and trial.evaluation_config_digest is not None
    return trial


@pytest.fixture
async def boards(session, users) -> SimpleNamespace:
    """Two datasets' stored rounds, committed; `shown` ran the default-effort
    configuration of `bare`, an ingested trial whose log stated no level."""
    shown = await _board(session, "shown", SHOWN, "1.0.0")
    other = await _board(session, "other", OTHER, "2.0.0")
    bare = await _ingest_job(session, efforts=())
    for column in (
        "agent_name",
        "model_name",
        "model_provider",
        "evaluation_config",
        "evaluation_config_digest",
    ):
        setattr(shown.trial, column, getattr(bare, column))
    await session.flush()
    await drain_score_queue(session)
    for board in (shown, other):
        await build_dataset_rounds(session, board.id)
    await session.commit()
    return SimpleNamespace(shown=shown, other=other, bare=bare)


async def _woken(session: AsyncSession, heard) -> list[str]:
    """The leaderboard subjects sent by what has committed since the last call."""
    return [s for s in await _sent(session, heard) if s.startswith("leaderboard:")]


async def _unbuild(session: AsyncSession, engine) -> None:
    """Replace the stored rounds with the unbuilt, unmarked headers the worker's start
    pass leaves, whose pages are computed on request."""
    await session.execute(sa.delete(StoredDatasetRounds))
    await session.commit()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    assert await backfill_dataset_headers(sessions) >= 2


@pytest.fixture(params=["stored rounds", "no built header"])
async def board_state(request, session, boards, isolated_engine) -> None:
    """Run a test with both boards' rounds stored, then with neither header built."""
    if request.param == "no built header":
        await _unbuild(session, isolated_engine)


async def _sweep(session: AsyncSession, *datasets: UUID) -> int:
    """Run the worker's round sweep with exactly *datasets* marked."""
    await session.execute(sa.delete(RoundRegistryMark))
    session.add_all(RoundRegistryMark(dataset_id=one) for one in datasets)
    await session.commit()
    return await register_completed_rounds(session)


async def _round(session: AsyncSession, boards: SimpleNamespace) -> CompletedRound:
    """Number both datasets' rounds and return the shown dataset's."""
    await _sweep(session, boards.shown.id, boards.other.id)
    found = await session.scalar(
        sa.select(CompletedRound).where(CompletedRound.dataset_id == boards.shown.id)
    )
    assert found is not None
    return found


@pytest.mark.usefixtures("board_state")
async def test_a_saved_name_wakes_the_datasets_that_credit_it(
    client, session, boards, isolated_engine
) -> None:
    """The profile route wakes the account's dataset when the name changes, and sends
    nothing when the same name is saved again."""
    session.info["score_projector"] = False
    name = {"first_name": "Ada", "last_name": "Lovelace"}
    async with _heard(isolated_engine) as heard:
        for expected in ([boards.shown.subject], []):
            saved = await client.put(
                "/settings/profile", json=name, headers=as_user(SHOWN)
            )
            assert saved.status_code == 200, saved.text
            assert await _woken(session, heard) == expected


@pytest.mark.usefixtures("board_state")
async def test_a_name_filled_at_sign_in_wakes_the_datasets_that_credit_it(
    session, boards, isolated_engine
) -> None:
    """Sign-in fills a missing name from WorkOS and wakes the account's dataset."""
    unnamed = sa.update(User).where(User.user_id == SHOWN).values(display_name=None)
    await session.execute(unnamed)
    session.add(Identity(provider="workos-test", subject="user_ada", user_id=SHOWN))
    await session.commit()
    lookup = AsyncMock()
    lookup.get.return_value = WorkOSUser(
        id="user_ada", email="ada@example.com", first_name="Ada", last_name="Lovelace"
    )
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    repository = DatabasePrincipalRepository(sessions, workos_users=lookup)
    async with _heard(isolated_engine) as heard:
        for expected in ([boards.shown.subject], []):
            signed = await repository.resolve("workos-test", "user_ada")
            assert signed is not None and signed.display_name == "Ada Lovelace"
            assert await _woken(session, heard) == expected
    lookup.get.assert_awaited_once()


async def test_an_uploaded_and_a_deleted_report_wake_its_rounds_dataset(
    client,
    session,
    boards,
    run_files,  # noqa: F811
    isolated_engine,
    tmp_path: Path,
) -> None:
    """The upload and delete routes each wake the dataset of the report's round."""
    target = await _round(session, boards)
    session.info["score_projector"] = False
    async with _heard(isolated_engine) as heard:
        published = await client.post(
            f"/rounds/{target.round_id}/analyses?producer=run-analysis",
            content=_report(tmp_path / "report"),
            headers={**as_user(SHOWN), "content-type": "application/gzip"},
        )
        assert published.status_code == 201, published.text
        assert await _woken(session, heard) == [boards.shown.subject]
        analysis_id = published.json()["analysis_id"]
        preview = await _preview(client, analysis_id, SHOWN)
        token = preview.json()["preview_token"]
        deleted = await _confirm(client, analysis_id, token, SHOWN)
        assert deleted.status_code == 200, deleted.text
        assert await _woken(session, heard) == [boards.shown.subject]


async def test_a_filed_plugin_report_wakes_its_rounds_dataset(
    session, boards, api_app, isolated_engine, tmp_path: Path
) -> None:
    """The worker's filing links a ready report to its round; a repeat changes
    nothing and sends nothing."""
    target = await _round(session, boards)
    queued = Analysis(
        target_kind=AnalysisTarget.ROUND,
        producer="run-analysis@0.4.0",
        agent="codex",
        submitted_by=SHOWN,
        status=AnalysisStatus.QUEUED,
    )
    place_round(queued, target, None)
    session.add(queued)
    await session.commit()
    result = PluginResult(exit_code=0, report=await _stored(api_app, tmp_path, REPORT))
    async with _heard(isolated_engine) as heard:
        for expected in ([boards.shown.subject], []):
            filed = await _file(session, api_app, queued.analysis_id, result=result)
            assert filed is not None and filed.status == AnalysisStatus.READY
            assert await _woken(session, heard) == expected


async def test_the_round_sweep_wakes_only_a_dataset_that_gains_a_round_id(
    session, boards, isolated_engine
) -> None:
    """A newly numbered round wakes its dataset; a sweep that inserts nothing, of that
    dataset or another, sends nothing."""
    assert await _sweep(session, boards.other.id) == 1
    async with _heard(isolated_engine) as heard:
        for expected in ([boards.shown.subject], []):
            await _sweep(session, boards.shown.id, boards.other.id)
            assert await _woken(session, heard) == expected


Writer = Callable[[], Awaitable[object]]


def _retain(boards: SimpleNamespace) -> None:
    """Leave a level on the shown dataset's trial that no digest row holds yet."""
    trial = boards.shown.trial
    kept = {RETAINED_REASONING_EFFORTS_KEY: ["medium"]}
    trial.harbor_payload = {**trial.harbor_payload, **kept}


def _ingest(session, boards, engine) -> Writer:
    """Job ingest: another job of the configuration arrives with a level."""
    return partial(_ingest_job, session, efforts=("medium",))


def _replay(session, boards, engine) -> Writer:
    """Receipt replay: an ingested trial is given its level."""
    evidence = results._TrialEvidence(
        authority="host_attested",
        retained_metrics=RETAINED,
        reasoning_efforts=("medium",),
    )
    candidate = results._TrialCandidate({"id": str(boards.bare.trial_id)}, evidence)

    async def replay() -> None:
        """Replay a receipt of the stored job that ran the trial."""
        job = await session.get_one(Job, boards.bare.job_id)
        await results._backfill_replayed_usage(session, job, [candidate], None, None)

    return replay


def _backfill(session, boards, engine) -> Writer:
    """The backfill command copies a level a trial retained."""
    _retain(boards)

    async def no_files(_trial_id: UUID) -> None:
        """No other trial kept a run folder."""

    return partial(backfill_reasoning_efforts, session, no_files)


def _rekey(session, boards, engine) -> Writer:
    """The worker-start re-key moves a recent trial's levels to its current digest."""
    _retain(boards)
    boards.shown.trial.evaluation_config_digest = "sha256:" + "0" * 64
    boards.shown.trial.finished_at = datetime.now(UTC)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    return partial(rekey_recent_trials, sessions)


@pytest.mark.usefixtures("board_state")
@pytest.mark.parametrize("writer", [_ingest, _replay, _backfill, _rekey])
async def test_a_new_effort_level_wakes_the_datasets_showing_that_configuration(
    session, boards, isolated_engine, writer
) -> None:
    """Each writer of observed efforts wakes the dataset whose rows show the
    configuration; running it again stores nothing and sends nothing."""
    write = writer(session, boards, isolated_engine)
    await session.commit()
    async with _heard(isolated_engine) as heard:
        for expected in ([boards.shown.subject], []):
            await write()
            assert await _woken(session, heard) == expected


#: For each rule by which the live page drops a trial, the write that trips it.
LEFT_OUT = {
    "owner only": lambda trial: (
        sa.update(Trial).where(Trial.trial_id == trial.trial_id).values(owner_only=True)
    ),
    "purged": lambda trial: (
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == trial.job_id)
        .values(purged_at=sa.func.now())
    ),
    "ineligible": lambda trial: (
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(eligible=False)
    ),
}


@pytest.mark.parametrize("rule", LEFT_OUT)
async def test_a_trial_the_live_page_leaves_out_wakes_nothing(
    client, session, boards, isolated_engine, rule
) -> None:
    """With no built header, a saved name wakes no dataset whose page counts none of
    the account's trials."""
    session.info["score_projector"] = False
    await _unbuild(session, isolated_engine)
    await session.execute(LEFT_OUT[rule](boards.shown.trial))
    await session.commit()
    name = {"first_name": "Ada", "last_name": "Lovelace"}
    async with _heard(isolated_engine) as heard:
        saved = await client.put("/settings/profile", json=name, headers=as_user(SHOWN))
        assert saved.status_code == 200, saved.text
        assert await _woken(session, heard) == []


async def test_a_refused_trials_effort_level_wakes_no_page(
    session, boards, isolated_engine
) -> None:
    """A trial refused after its level was recorded rolls the level back with its
    savepoint, so the job wakes no page for its configuration."""
    await session.commit()
    refused = {"reward": {"status": "scored"}}
    async with _heard(isolated_engine) as heard:
        summary = await _deliver(
            session, uuid4(), efforts=("medium",), reward_errors=refused
        )
        assert summary.n_quarantined == 1
        assert await _woken(session, heard) == []


async def test_a_backfill_that_fails_midway_has_woken_the_pages_of_its_saved_rows(
    session, boards, isolated_engine, monkeypatch, tmp_path: Path
) -> None:
    """Two datasets ran two default configurations; the second trial's store raising
    leaves the first one's level saved, and its dataset's wake already sent."""
    third = await _board(session, "third", OTHER, "3.0.0")
    document = {**boards.bare.evaluation_config, "harness_version": "0.0.1"}
    for column in ("agent_name", "model_name", "model_provider"):
        setattr(third.trial, column, getattr(boards.bare, column))
    third.trial.evaluation_config = document
    third.trial.evaluation_config_digest = round_identity_digest(document)
    assert third.trial.evaluation_config_digest != boards.bare.evaluation_config_digest
    await session.flush()
    await drain_score_queue(session)
    await build_dataset_rounds(session, third.id)
    await session.commit()
    # The backfill takes its rows in trial id order.
    ordered = sorted((boards.shown, third), key=lambda board: board.trial.trial_id)
    folders = {
        board.trial.trial_id: _log(tmp_path / str(at), board.trial, CLAUDE_SESSION)
        for at, board in enumerate(ordered)
    }
    store, saved = reasoning_effort_backfill._store, []

    async def fail_after_one(db, row, levels):
        """Store the first trial's levels, then fail as a lost database would."""
        if saved:
            raise RuntimeError("the database is gone")
        saved.append(row.trial_id)
        return await store(db, row, levels)

    monkeypatch.setattr(reasoning_effort_backfill, "_store", fail_after_one)
    first = ordered[0].subject
    async with _heard(isolated_engine) as heard:
        with pytest.raises(RuntimeError, match="the database is gone"):
            await backfill_reasoning_efforts(session, _resolver(folders, tmp_path))
        await session.rollback()
        assert await _woken(session, heard) == [first]


async def _going_run(
    session: AsyncSession,
    dataset_id: UUID,
    members: list[Task],
    *,
    runner: str = SHOWN,
    owner_only: bool = False,
) -> list[JobSubmission]:
    """A run of every member as one run group, as its launch records it, each job still
    running; *owner_only* lets only *runner* count it."""
    digest = "sha256:" + hashlib.sha256(uuid4().bytes).hexdigest()
    group = RunGroup(
        dataset_id=dataset_id,
        dataset_manifest_digest=digest,
        submitted_by=runner,
        idempotency_key=uuid4().hex,
        request_digest=digest,
        task_set_digest=digest,
        n_attempts=1,
        selected_task_count=len(members),
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=Decimal(0),
        planned_trial_count=len(members),
        environment="docker",
        owner_only=owner_only,
    )
    session.add(group)
    await session.flush()
    jobs = []
    for ordinal, task in enumerate(members):
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        job = await _run(session, task, status=RunStatus.RUNNING, submitted_by=runner)
        if owner_only:
            job.harbor_job_config = {"owner_only": True}
        session.add(
            RunGroupJob(
                group_id=group.group_id, task_id=task.task_id, job_id=job.job_id
            )
        )
        await _slot(session, group, task, job)
        jobs.append(job)
    return jobs


async def _finish(
    session: AsyncSession, job: JobSubmission, task: Task, *, owner_only: bool = False
) -> None:
    """Land *job*'s scored trial and end the job, as its results and status arrive."""
    trial = await _score(session, job, task, seed=task.name, config_version="1.0.0")
    trial.owner_only = owner_only
    job.status = RunStatus.SUCCEEDED


async def _caught_up(engine) -> None:
    """Run the rebuilds the committed changes asked for, as the analyze worker does."""
    await rebuild_all_marked(async_sessionmaker(engine, expire_on_commit=False))


@pytest.fixture(params=["stored rounds", "no built header"])
async def going(request, session, users, isolated_engine) -> SimpleNamespace:
    """A public run of a four-task dataset, scored on its first task with three jobs
    still running, and a second dataset; both get built headers or neither does."""
    dataset = await _publication(session, name="going", seed="going", task_count=4)
    members = [
        await _member(session, dataset, ordinal=i, seed="going") for i in range(4)
    ]
    await insert_reviewed_binding_for(session, "dev-admin", dataset, "app-going")
    other = await _board(session, "other", OTHER, "2.0.0")
    jobs = await _going_run(session, dataset, members)
    await _finish(session, jobs[0], members[0])
    await session.commit()
    await _caught_up(isolated_engine)
    if request.param == "stored rounds":
        for built in (dataset, other.id):
            await build_dataset_rounds(session, built)
        await session.commit()
    else:
        await _unbuild(session, isolated_engine)
    assert not await marks_of(session, [await _header(session, dataset)], owed=True)
    return SimpleNamespace(
        id=dataset, members=members, jobs=jobs, subject=f"leaderboard:{dataset}"
    )


async def _progress(session: AsyncSession, dataset_id: UUID) -> int:
    """How many tasks the page's closest incomplete round covers, read as a visitor."""
    page = await dataset_leaderboard(
        session,
        None,
        dataset_id,
        limit=20,
        offset=0,
        incomplete_offset=0,
        missing_limit=20,
        missing_offset=0,
        section="progress",
    )
    assert page.nearest_incomplete_round is not None
    return page.nearest_incomplete_round.covered_task_count


async def _header(session: AsyncSession, dataset_id: UUID) -> UUID:
    """The board id of the dataset's rounds header."""
    board = await session.scalar(
        sa.select(StoredDatasetRounds.board_id).where(
            StoredDatasetRounds.dataset_id == dataset_id
        )
    )
    assert board is not None
    return board


async def _held(session: AsyncSession, boards: list[UUID]) -> list[UUID]:
    """Those of *boards* whose mark is a held score."""
    marks = await marks_of(session, boards)
    return [board for board in boards if marks.get(board, ("", ""))[1] == SCORE]


async def _no_drain_start() -> None:
    """A worker's drain starter; the test runs the drain itself."""


@pytest.mark.parametrize("lane", ["its own commit", "the score drain"])
async def test_a_public_score_held_mid_run_wakes_its_dataset_page(
    session, going, isolated_engine, monkeypatch, lane
) -> None:
    """A public score in a run still going keeps its mark held, yet its page's closest
    incomplete round grows, so each commit with such a score wakes that page alone."""
    assert await _progress(session, going.id) == 1
    scored = 1
    if lane == "the score drain":
        # A drain starter lets a commit spanning two families leave both for the drain.
        monkeypatch.setattr(score_drain, "_starter", _no_drain_start)
        scored = 2
    async with _heard(isolated_engine) as heard:
        for index in range(1, 1 + scored):
            await _finish(session, going.jobs[index], going.members[index])
        await session.commit()
        if lane == "the score drain":
            factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
            assert await score_projection.drain_queued(factory) == scored
        woken = await _woken(session, heard)
    assert await _progress(session, going.id) == 1 + scored
    header = await _header(session, going.id)
    assert await _held(session, [header]) == [header]
    # The drain projects one family per commit, and each commit sends its own wake.
    assert woken == [going.subject] * scored


async def test_a_private_score_held_mid_run_wakes_no_page(
    session, users, isolated_engine
) -> None:
    """A run only its runner counts holds a score on that runner's custom group, never
    on the community rounds, so it wakes no page."""
    dataset = await _publication(session, name="private", seed="private", task_count=2)
    members = [
        await _member(session, dataset, ordinal=i, seed="private") for i in range(2)
    ]
    await insert_reviewed_binding_for(session, "dev-admin", dataset, "app-private")
    group = await _group(session, dataset, members, kind="custom", creator=OTHER)
    first = await _run(session, members[0], status=RunStatus.SUCCEEDED)
    await _score(session, first, members[0], seed="first", config_version="1.0.0")
    await session.commit()
    await _caught_up(isolated_engine)
    custom = list(
        await session.scalars(
            sa.select(AnalyzeDatasetStats.board_id).where(
                AnalyzeDatasetStats.dataset_id == dataset,
                AnalyzeDatasetStats.group_id == group,
            )
        )
    )
    assert custom
    assert not await marks_of(session, custom, owed=True)
    jobs = await _going_run(session, dataset, members, runner=OTHER, owner_only=True)
    async with _heard(isolated_engine) as heard:
        await _finish(session, jobs[0], members[0], owner_only=True)
        await session.commit()
        woken = await _woken(session, heard)
    assert await _held(session, custom) == custom
    headers = await session.scalars(
        sa.select(StoredDatasetRounds.board_id).where(
            StoredDatasetRounds.dataset_id == dataset
        )
    )
    assert not await _held(session, list(headers))
    assert woken == []


async def test_a_held_score_whose_projection_rolls_back_wakes_no_page(
    session, going, isolated_engine, monkeypatch
) -> None:
    """A family's projection that fails after its mark rolls its savepoint back, so the
    commit keeps the score but sends no wake for the mark it undid."""

    async def failing(*_args: object) -> None:
        """Fail the dequeue that ends a family's projection."""
        raise RuntimeError("the dequeue failed")

    monkeypatch.setattr(score_projection, "_dequeue", failing)
    async with _heard(isolated_engine) as heard:
        await _finish(session, going.jobs[1], going.members[1])
        await session.commit()
        woken = await _woken(session, heard)
    stamps = list(
        await session.scalars(
            sa.select(ScoreRefreshQueue.failed_at).where(
                ScoreRefreshQueue.task_name == going.members[1].name
            )
        )
    )
    assert stamps and None not in stamps
    assert woken == []
