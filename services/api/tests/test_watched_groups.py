"""A saved group its owner watches: when its runs finish, an analysis of the trials no
report has read starts by itself, once per set of trials."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from leaderboard_groups_support import comparison_document
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board import _scored
from test_analyze_board_public import _board, _dataset, _group, _round
from test_analyze_new_trials import _report
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _trial,
)
from test_custom_benchmark_rounds_api import (
    _group as _run_group,
)
from test_dataset_reads_api import READER, _run, _score
from test_leaderboard_groups import _save, _settings

from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisTrial,
    AnalyzeGroupStats,
    JobSubmission,
    LeaderboardGroup,
    PluginSettings,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptInitialJob,
    RunGroupAttemptSlot,
    RunGroupJob,
    RunGroupSampleOrdinal,
    RunGroupTarget,
    ScoreRefreshQueue,
    User,
    WatchedGroup,
)
from ge_api.services import plugin_runs, watched_groups
from ge_api.services.analyze_parts import clear_mark, mark_boards, marks_of
from ge_api.services.analyze_rebuild import REBUILD_KEY, RUN_FINISHED_KEY
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.services.score_projection import QUEUE_COLUMNS, project_pending
from ge_api.services.watched_groups import (
    finished_watched_owners,
    launch_watched_groups,
    set_watched,
)
from ge_api.settings import get_api_settings
from ge_api.testing import as_user, drain_queued, drain_score_queue, worker_sessions
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


@pytest.fixture(autouse=True)
def _catalog_admits_the_model(monkeypatch) -> None:  # noqa: ANN001
    """The credential's live catalog is the jobs suites' concern; here it admits."""

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)


@pytest.fixture(autouse=True)
def _deployment_has_its_gateway(api_app, monkeypatch) -> None:  # noqa: ANN001
    """The deployment has its gateway, which every API-key run must go through."""
    from test_plugin_runs_api import _with_gateway

    _with_gateway(api_app, monkeypatch)


async def _set_up_plugin(client, launch: str = "everyone") -> None:  # noqa: ANN001
    """The admin's run-analysis settings on their own key, by default open to everyone
    with the watcher's own pick saved."""
    from test_plugin_runs_api import _set_up

    await _set_up(client, launch)


def _benchmark_url(benchmark, group) -> str:  # noqa: ANN001
    """A benchmark group's watch route."""
    return (
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/groups/{group}/watch"
    )


def _dataset_url(dataset, group) -> str:  # noqa: ANN001
    """A dataset group's watch route."""
    return f"/datasets/{dataset}/leaderboard/groups/{group}/watch"


async def _watch(client, url: str, user: str, watched: bool = True):  # noqa: ANN001, ANN202
    """Turn watching on or off as *user*."""
    return await client.put(url, json={"watched": watched}, headers=as_user(user))


async def _saved_group(client, session, benchmark, name: str = "Group 2") -> str:  # noqa: ANN001
    """Save a comparison group over every member, as the editor does: its id."""
    settings = await _settings(client, benchmark)
    group = comparison_document(
        settings, name=name, task_version_to=1, harness_versions={"codex": ["1.0.0"]}
    )
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    await drain_score_queue(session)
    return group["group_id"]


async def _row(session, group: str | UUID) -> WatchedGroup | None:  # noqa: ANN001
    """The group's watch row as stored now."""
    return await session.scalar(
        sa.select(WatchedGroup)
        .join(LeaderboardGroup, LeaderboardGroup.id == WatchedGroup.group_row_id)
        .where(LeaderboardGroup.group_id == UUID(str(group)))
        .execution_options(populate_existing=True)
    )


async def _slot(session, group, task, job, target=0) -> None:  # noqa: ANN001
    """Give *job* its logical slot in the run, as `finalize_run_group` records it; a
    second model of the run sits on its own *target*."""
    if await session.get(RunGroupTarget, (group.group_id, target)) is None:
        session.add(
            RunGroupTarget(
                group_id=group.group_id,
                ordinal=target,
                harness="codex",
                model_name=f"m{target}" if target else "m",
            )
        )
    if await session.get(RunGroupSampleOrdinal, (group.group_id, 0)) is None:
        session.add(
            RunGroupSampleOrdinal(
                group_id=group.group_id, sample_ordinal=0, n_attempts=group.n_attempts
            )
        )
    await session.flush()
    slot = RunGroupAttemptSlot(
        slot_id=uuid4(),
        group_id=group.group_id,
        task_id=task.task_id,
        target_ordinal=target,
        sample_ordinal=0,
    )
    session.add(slot)
    await session.flush()
    ids = dict(slot_id=slot.slot_id, group_id=group.group_id, task_id=task.task_id)
    session.add(RunGroupAttemptInitialJob(**ids, job_id=job.job_id))
    session.add(RunGroupAttemptExecution(**ids, attempt_number=0, job_id=job.job_id))
    await session.flush()
    session.add(
        RunGroupAttemptCurrentExecution(
            slot_id=slot.slot_id, attempt_number=0, job_id=job.job_id
        )
    )
    await session.flush()


def _fail_retryably(job) -> None:  # noqa: ANN001
    """Fail *job* as a rate limit does: a reason the automatic scheduler decides on."""
    job.status = RunStatus.FAILED
    job.failure_stage, job.failure_reason = "agent", "rate_limit"
    job.failure_retryable = True


async def _asked(session, job) -> set:  # noqa: ANN001
    """The owners a drain of *job*'s queued change asks for as its run's end, past the
    gap, as a commit does."""
    info = session.sync_session.info
    info.pop(REBUILD_KEY, None)
    info.pop(RUN_FINISHED_KEY, None)
    await session.flush()
    queued = (
        await session.execute(
            sa.select(*QUEUE_COLUMNS).where(ScoreRefreshQueue.job_id == job.job_id)
        )
    ).all()
    assert queued, "the job's change queued nothing"
    await drain_queued(session, queued)
    return set(info.pop(RUN_FINISHED_KEY, set()))


async def test_a_watched_owners_job_in_no_run_asks_within_the_gap(
    client, session, users
):
    """A job in no run ends nothing, so a burst on a watched owner shares passes too."""
    _, tasks, launch, _ = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    assert await _asked(session, job) == set()


async def _watched_run(client, session):  # noqa: ANN001, ANN202
    """A watched group over a benchmark with a finished run, its trials read by nobody:
    the benchmark, its tasks, the run group and the group's id."""
    benchmark, tasks, launch = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)
    assert (
        await _watch(client, _benchmark_url(benchmark, group), OWNER)
    ).status_code == 200
    return benchmark, tasks, launch, group


async def _launch(api_app, session, kind: str, owner: UUID) -> None:  # noqa: ANN001
    """The check a rebuild pass ends with."""
    await launch_watched_groups(
        worker_sessions(session),
        api_app.state.services,
        get_api_settings(),
        # Only its presence is read: the key's price is `_with_gateway`'s stub.
        object(),  # type: ignore[arg-type]
        kind,
        owner,
    )


async def _analyses(session) -> list[Analysis]:  # noqa: ANN001
    """Every analysis stored now, newest last."""
    return list(
        await session.scalars(
            sa.select(Analysis)
            .order_by(Analysis.created_at)
            .execution_options(populate_existing=True)
        )
    )


async def test_watching_is_off_until_an_owner_turns_it_on(client, session, users):
    """A saved group is not watched by default, and its owner turns that on and off."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)
    url = _benchmark_url(benchmark, group)

    assert (await client.get(url, headers=as_user(OWNER))).json() == {"watched": False}

    response = await _watch(client, url, OWNER)
    assert response.status_code == 200, response.text
    assert response.json() == {"watched": True}
    assert (await client.get(url, headers=as_user(OWNER))).json() == {"watched": True}
    assert (await _row(session, group)).watched_by == OWNER

    assert (await _watch(client, url, OWNER, False)).json() == {"watched": False}
    assert await _row(session, group) is None


async def test_a_stranger_cannot_watch_a_benchmark_group(client, session, users):
    """Someone with no edit access to the benchmark sees no such group."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)

    response = await _watch(client, _benchmark_url(benchmark, group), STRANGER)

    assert response.status_code == 404
    assert await _row(session, group) is None


async def test_a_benchmark_with_no_saved_group_has_nothing_to_watch(
    client, session, users
):
    """A benchmark's default group has no row until someone saves one, so no watch."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)

    response = await _watch(client, _benchmark_url(benchmark, LEGACY_GROUP_ID), OWNER)

    assert response.status_code == 404


async def test_only_an_admin_watches_a_public_group(client, session, users):
    """A public group is an admin's to change, so it is an admin's to watch."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    url = _dataset_url(dataset, group)

    assert (await _watch(client, url, READER)).status_code == 403
    assert await _row(session, group) is None

    assert (await _watch(client, url, ADMIN)).status_code == 200
    assert (await _row(session, group)).watched_by == ADMIN


async def test_a_reader_watches_their_own_dataset_group(client, session, users):
    """A reader's custom group on a public dataset is theirs to watch."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)

    response = await _watch(client, _dataset_url(dataset, group), READER)

    assert response.status_code == 200, response.text
    assert (await _row(session, group)).watched_by == READER


async def test_reading_a_dataset_groups_watch_takes_no_group_lock(
    client, session, users
):
    """A launch holds the group's lock across network calls, so a read must not wait."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001, ANN002
        """Keep each statement the read sends."""
        statements.append(statement)

    sa.event.listen(Engine, "before_cursor_execute", record)
    try:
        response = await client.get(
            _dataset_url(dataset, group), headers=as_user(READER)
        )
    finally:
        sa.event.remove(Engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    reads = [line for line in statements if "leaderboard_groups" in line]
    assert reads and not [line for line in reads if "FOR UPDATE" in line]


async def test_a_watch_goes_with_its_group(client, session, users):
    """Deleting a saved group deletes its watch."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    await _watch(client, _dataset_url(dataset, group), READER)
    row_id = (await _row(session, group)).group_row_id

    deleted = await client.delete(
        f"/datasets/{dataset}/leaderboard/groups/{group}", headers=as_user(READER)
    )

    assert deleted.status_code == 204, deleted.text
    left = sa.select(sa.func.count()).select_from(WatchedGroup)
    assert await session.scalar(left.where(WatchedGroup.group_row_id == row_id)) == 0


async def test_only_the_last_job_of_a_watched_run_asks_as_its_end(
    client, session, users
):
    """A 258-job run ends once, not once per job."""
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    first, _ = await _trial(session, launch, tasks[0], model="model-c")
    second, _ = await _trial(session, launch, tasks[1], model="model-c")
    await _slot(session, launch, tasks[0], first)
    await _slot(session, launch, tasks[1], second)
    second.status = RunStatus.RUNNING
    await session.flush()

    assert await _asked(session, first) == set()

    second.status = RunStatus.SUCCEEDED
    await session.flush()

    assert await _asked(session, second) == {("benchmark", benchmark.benchmark_id)}


async def test_a_drain_reads_its_runs_end_once(client, session, users, monkeypatch):
    """The mark and the watched ask share one read of the run's end, so one lock."""
    from ge_api.services import watched_groups

    _, tasks, launch, _ = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], job)
    await session.flush()
    reads: list[bool] = []
    original = watched_groups._closed_runs

    async def counted(active, jobs, *, take_turns):
        """Count each read of the runs' end, then read it."""
        reads.append(take_turns)
        return await original(active, jobs, take_turns=take_turns)

    monkeypatch.setattr(watched_groups, "_closed_runs", counted)
    await drain_score_queue(session, rebuild=False)

    assert reads == [True]


async def test_a_run_ending_on_a_job_with_no_trial_still_asks(client, session, users):
    """79 of 356 production runs end on a job with no trial; each still finished."""
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    job = await _run(session, tasks[0], status=RunStatus.RUNNING, submitted_by=OWNER)
    session.add(
        RunGroupJob(
            group_id=launch.group_id, task_id=tasks[0].task_id, job_id=job.job_id
        )
    )
    await session.flush()
    await _slot(session, launch, tasks[0], job)
    job.status = RunStatus.CANCELLED
    await session.flush()

    assert await _asked(session, job) == {("benchmark", benchmark.benchmark_id)}


async def test_a_run_no_one_watches_asks_for_what_it_marked(client, session, users):
    """Watching only adds an owner with no mark: a marked board asks either way."""
    benchmark, tasks, launch = await _scored(session)
    await drain_score_queue(session)
    await _saved_group(client, session, benchmark)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], job)

    assert await _asked(session, job) == {("benchmark", benchmark.benchmark_id)}


async def test_a_job_still_ingesting_keeps_the_run_open(client, session, users):
    """Harbor's proof lands before the results do, and `status` waits for them."""
    _, tasks, launch, _ = await _watched_run(client, session)
    done, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], done)
    ingesting, _ = await _trial(session, launch, tasks[1], model="model-c")
    await _slot(session, launch, tasks[1], ingesting)
    ingesting.status = RunStatus.RUNNING
    ingesting.terminal_status = RunStatus.SUCCEEDED

    assert await _asked(session, done) == set()


async def test_a_launch_locks_the_group_before_the_watch() -> None:
    """The dataset toggle's route takes them in this order; the other could deadlock."""
    locked: list[type] = []

    class Session:
        """A session that records each row lock and finds no row."""

        async def get(self, table, _row, with_for_update=False):  # noqa: ANN001, ANN202
            """Record a lock, and find nothing."""
            if with_for_update:
                locked.append(table)

    await watched_groups._launch_group(  # noqa: SLF001
        Session(), None, None, None, None, None, uuid4()
    )

    assert locked == [LeaderboardGroup, WatchedGroup]


async def test_a_retry_still_running_keeps_the_run_open(client, session, users):
    """A replacement job has no `run_group_jobs` row, and its run is not finished."""
    _, tasks, launch, _ = await _watched_run(client, session)
    failed, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], failed)
    retry, _ = await _trial(session, launch, tasks[0], model="model-c", member=False)
    current = await session.scalar(
        sa.select(RunGroupAttemptCurrentExecution).where(
            RunGroupAttemptCurrentExecution.job_id == failed.job_id
        )
    )
    slot = current.slot_id
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot,
            group_id=launch.group_id,
            task_id=tasks[0].task_id,
            attempt_number=1,
            job_id=retry.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=failed.job_id,
        )
    )
    await session.flush()
    current.attempt_number, current.job_id = 1, retry.job_id
    retry.status = RunStatus.RUNNING
    await session.flush()

    assert await _asked(session, failed) == set()


async def test_a_failure_awaiting_its_retry_decision_keeps_the_run_open(
    client, session, users
):
    """`status` flips before `finish` decides, so this ask would always come early."""
    _, tasks, launch, _ = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], job)
    _fail_retryably(job)

    assert await _asked(session, job) == set()


async def test_a_retry_decision_that_replaces_nothing_asks(client, session, users):
    """92 of 220 production decisions left no replacement whose end could ask."""
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], job)
    _fail_retryably(job)
    await session.flush()
    session.sync_session.info.pop(REBUILD_KEY, None)

    result = await schedule_automatic_run_group_retries(
        session, now=FINISHED, limit=1, source_job_ids=[job.job_id]
    )

    assert result.refused == 1
    assert session.sync_session.info.pop(REBUILD_KEY) == {
        ("benchmark", benchmark.benchmark_id)
    }


async def test_a_group_awaiting_a_retry_decision_waits(client, session, users, api_app):
    """A launch now would read a partial set, and its replacement would launch again."""
    await _set_up_plugin(client)
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c", failed=True)
    await _slot(session, launch, tasks[0], job)
    _fail_retryably(job)
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []


async def test_a_closed_run_asks_beside_a_run_still_going(client, session, users):
    """One commit can hold jobs of two runs; the one going holds only itself."""
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    closed, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], closed)
    other = await _run_group(session, benchmark, tasks)
    ended, _ = await _trial(session, other, tasks[0], model="model-d")
    await _slot(session, other, tasks[0], ended)
    going, _ = await _trial(session, other, tasks[1], model="model-d")
    await _slot(session, other, tasks[1], going)
    going.status = RunStatus.RUNNING
    await session.flush()

    owners = await finished_watched_owners(
        session,
        {(tasks[0].org, tasks[0].name)},
        {closed.job_id, ended.job_id},
    )

    assert owners == [("benchmark", benchmark.benchmark_id)]


async def test_a_finished_group_starts_one_analysis_of_its_new_trials(
    client, session, users, api_app
):
    """The analysis names the watcher's runs and the trials no report has read, under
    the watcher's name."""
    await _set_up_plugin(client)
    benchmark, _, _, group = await _watched_run(client, session)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    (analysis,) = await _analyses(session)
    assert analysis.submitted_by == OWNER
    assert analysis.producer.startswith("run-analysis@")
    named = await session.scalars(
        sa.select(AnalysisTrial.trial_id).where(
            AnalysisTrial.analysis_id == analysis.analysis_id
        )
    )
    jobs = await session.scalars(
        sa.select(AnalysisJob.job_id).where(
            AnalysisJob.analysis_id == analysis.analysis_id
        )
    )
    assert len(set(named)) == 6 and len(set(jobs)) == 6
    assert (await _row(session, group)).launched_digest


async def test_a_dataset_group_starts_an_analysis_too(client, session, users, api_app):
    """A public dataset's group takes the same path, as whoever watches it."""
    await _set_up_plugin(client)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    await _round(session, members)
    await drain_score_queue(session)
    await _watch(client, _dataset_url(dataset, group), READER)

    await _launch(api_app, session, "dataset", dataset)

    (analysis,) = await _analyses(session)
    assert analysis.submitted_by == READER


async def test_the_same_trials_never_launch_twice(client, session, users, api_app):
    """A second pass over the same new trials starts nothing."""
    await _set_up_plugin(client)
    benchmark, _, _, _ = await _watched_run(client, session)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    (first,) = await _analyses(session)
    first.status = "failed"
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    assert len(await _analyses(session)) == 1


async def test_a_new_trial_starts_another_analysis(client, session, users, api_app):
    """The set changed, so the digest does not match and the next pass launches."""
    await _set_up_plugin(client)
    benchmark, tasks, launch, _ = await _watched_run(client, session)
    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    (first,) = await _analyses(session)
    first.status = "failed"
    for task in tasks:
        await _trial(session, launch, task, model="model-c", reward=0.9)
    await drain_score_queue(session)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert len(await _analyses(session)) == 2


async def test_a_group_with_a_job_still_running_waits(client, session, users, api_app):
    """Nothing starts while any run on the group's boards has a job going."""
    await _set_up_plugin(client)
    benchmark, tasks, launch, group = await _watched_run(client, session)
    job, _ = await _trial(session, launch, tasks[0], model="model-c")
    await _slot(session, launch, tasks[0], job)
    job.status = RunStatus.RUNNING
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None


async def test_a_dataset_group_waits_for_a_run_still_going(
    client, session, users, api_app
):
    """A dataset's board stores no run ids, so its trials name the runs to wait for."""
    await _set_up_plugin(client)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    ((_, scored), *_) = await _round(session, members)
    await drain_score_queue(session)
    await _watch(client, _dataset_url(dataset, group), READER)
    benchmark, _ = await _benchmark(session, 1)
    run = await _run_group(session, benchmark, members)
    going = await _run(session, members[1], status=RunStatus.RUNNING)
    for member, job in ((members[0], scored), (members[1], going.job_id)):
        ids = {"group_id": run.group_id, "task_id": member.task_id, "job_id": job}
        session.add(RunGroupJob(**ids))
        await session.flush()
        await _slot(session, run, member, SimpleNamespace(job_id=job))

    await _launch(api_app, session, "dataset", dataset)

    assert await _analyses(session) == []


async def test_a_watcher_who_lost_the_benchmark_starts_nothing(
    client, session, users, api_app
):
    """A launch asks what the toggle asked, so a revoked share ends an editor's."""
    await _set_up_plugin(client)
    benchmark, _, _, group = await _watched_run(client, session)
    session.add(User(user_id="former-editor", role=Role.CONTRIBUTOR, is_active=True))
    await session.flush()
    (await _row(session, group)).watched_by = "former-editor"
    await session.flush()
    await session.execute(sa.update(JobSubmission).values(submitted_by="former-editor"))

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []


async def test_a_watcher_moved_off_contributor_starts_nothing(
    client, session, users, api_app
):
    """The toggle's route needs the contributor role, so a launch asks for it again."""
    await _set_up_plugin(client)
    benchmark, _, _, _ = await _watched_run(client, session)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(role=Role.LAB)
    )
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []


async def test_an_archived_benchmark_starts_nothing(client, session, users, api_app):
    """A benchmark being deleted waits as archived, and takes no new analysis."""
    await _set_up_plugin(client)
    benchmark, _, _, _ = await _watched_run(client, session)
    benchmark.archived_at = FINISHED
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []


async def test_a_refusal_is_logged_and_stores_no_digest(
    client, session, users, api_app, caplog
):
    """A plugin not set up refuses, so the next event tries again."""
    benchmark, _, _, group = await _watched_run(client, session)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None
    assert "watched group launch refused" in caplog.text


async def test_a_failed_launch_checks_the_other_groups_then_fails_the_pass(
    client, session, users, api_app, caplog, monkeypatch
):
    """A launch that breaks leaves the owner's next group to run, then raises, because
    nothing else asks again once a run has ended."""
    benchmark, _, _, _ = await _watched_run(client, session)
    second = await _saved_group(client, session, benchmark, name="Group 3")
    url = _benchmark_url(benchmark, second)
    assert (await _watch(client, url, OWNER)).status_code == 200
    checked: list[UUID] = []

    async def flaky(*args) -> None:  # noqa: ANN002
        """The first group's launch breaks outright, and the next one is reached."""
        checked.append(args[-1])
        if len(checked) == 1:
            raise RuntimeError("temporal unavailable")

    monkeypatch.setattr(watched_groups, "_launch_group", flaky)

    with pytest.raises(RuntimeError, match="watched group launches failed"):
        await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    assert len(set(checked)) == 2
    assert "watched group launch failed" in caplog.text


async def test_a_retried_pass_starts_only_the_group_that_failed(
    client, session, users, api_app, monkeypatch
):
    """Temporal's retry finds the launched group's digest, so it pays once per group."""
    await _set_up_plugin(client)
    benchmark, _, _, _ = await _watched_run(client, session)
    second = await _saved_group(client, session, benchmark, name="Group 3")
    url = _benchmark_url(benchmark, second)
    assert (await _watch(client, url, OWNER)).status_code == 200
    started: list[int] = []
    launch = watched_groups.launch_plugin_run

    async def second_breaks(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """The second launch breaks once, and every other one goes through."""
        started.append(1)
        if len(started) == 2:
            raise RuntimeError("temporal unavailable")
        return await launch(*args, **kwargs)

    monkeypatch.setattr(watched_groups, "launch_plugin_run", second_breaks)

    with pytest.raises(RuntimeError, match="watched group launches failed"):
        await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert len(started) == 3
    rows = await session.scalars(
        sa.select(WatchedGroup).execution_options(populate_existing=True)
    )
    assert [bool(row.launched_digest) for row in rows] == [True, True]


async def test_a_board_the_pass_left_marked_holds_its_launch_and_fails_the_pass(
    client, session, users, api_app
):
    """A rebuild that failed left the old board, whose trials miss the run that just
    ended, so nothing launches from it and the pass retries."""
    await _set_up_plugin(client)
    benchmark, _, _, group = await _watched_run(client, session)
    board = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id)
        .where(AnalyzeGroupStats.group_id == UUID(group))
        .limit(1)
    )
    await mark_boards(session, [board])

    with pytest.raises(RuntimeError, match="watched group launches failed"):
        await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None

    marks = await marks_of(session, [board])
    await clear_mark(session, board, marks[board][0])
    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    assert len(await _analyses(session)) == 1


async def test_a_board_held_for_a_run_waits_and_does_not_fail_the_pass(
    client, session, users, api_app
):
    """A score mark is a board held for a run its stored runs may not name yet: the
    check launches nothing and raises nothing, since that run's end asks again."""
    await _set_up_plugin(client)
    benchmark, tasks, _, group = await _watched_run(client, session)
    board = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id)
        .where(AnalyzeGroupStats.group_id == UUID(group))
        .limit(1)
    )
    await mark_boards(session, [board], "score", [(tasks[0].org, tasks[0].name, [])])

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)
    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None


async def test_two_first_watches_at_once_keep_the_first(
    client, session, users, monkeypatch
):
    """The second of two first clicks read no row, then finds one at its insert."""
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    group = await _saved_group(client, session, benchmark)
    row = await session.scalar(
        sa.select(LeaderboardGroup).where(LeaderboardGroup.group_id == UUID(group))
    )
    await set_watched(session, row, OWNER, True)

    async def nothing_yet(*_args, **_kwargs) -> None:  # noqa: ANN002, ANN003
        """What the second request read, before the first one wrote."""

    monkeypatch.setattr(session, "get", nothing_yet)

    assert await set_watched(session, row, ADMIN, True) is True
    assert (await _row(session, group)).watched_by == OWNER


@pytest.mark.parametrize("own", [False, True])
async def test_admins_only_sends_only_the_watchers_own_runs(
    client, session, users, api_app, own: bool
):
    """Nobody else's run files reach the admin's credential unasked (TM-30), since the
    switch says only an admin chooses what it reads; an admin's own runs still go."""
    await _set_up_plugin(client, "admins")
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    if own:
        await session.execute(sa.update(JobSubmission).values(submitted_by=ADMIN))
    await drain_score_queue(session)
    await _watch(client, _dataset_url(dataset, group), ADMIN)

    await _launch(api_app, session, "dataset", dataset)

    assert len(await _analyses(session)) == int(own)


async def test_a_plugin_no_admin_has_saved_is_open_to_a_watchers_own_pick(
    client, session, users, api_app
):
    """With no saved switch the plugin reads as Everyone, so a watcher's launch names
    the runs a click of theirs could, on their own pick."""
    from test_plugin_runs_api import CODEX_PICK, _credential

    credential_id = await _credential(client, ADMIN)
    saved = await client.put(
        "/settings/plugins/mine/run-analysis",
        json={**CODEX_PICK, "credential_id": credential_id},
        headers=as_user(ADMIN),
    )
    assert saved.status_code == 200, saved.text
    assert await session.get(PluginSettings, "run-analysis") is None
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    await _round(session, members)
    await drain_score_queue(session)
    await _watch(client, _dataset_url(dataset, group), ADMIN)

    await _launch(api_app, session, "dataset", dataset)

    assert len(await _analyses(session)) == 1


async def test_a_launch_the_watcher_may_not_start_is_refused(
    client, session, users, api_app, caplog
):
    """Watching adds no way around the plugin's launch switch."""
    await _set_up_plugin(client)
    settings = await session.get(PluginSettings, "run-analysis")
    settings.launch = PluginLaunch.ADMINS
    await session.flush()
    benchmark, _, _, group = await _watched_run(client, session)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None


async def test_a_trial_a_report_has_read_is_not_new(client, session, users, api_app):
    """When a report the watcher reads covers every trial, nothing is left to do."""
    await _set_up_plugin(client)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    trials = await _round(session, members)
    await drain_score_queue(session)
    await _watch(client, _dataset_url(dataset, group), READER)
    await _report(session, trials, by=READER)

    await _launch(api_app, session, "dataset", dataset)

    assert len(await _analyses(session)) == 1  # only the report above


async def test_another_persons_runs_are_left_out(client, session, users, api_app):
    """The watcher sends only runs a launch of theirs may name."""
    await _set_up_plugin(client)
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=READER)
    await _round(session, members)
    jobs, theirs = [], []
    for index, member in enumerate(members):
        job = await _run(
            session, member, status=RunStatus.SUCCEEDED, submitted_by=STRANGER
        )
        trial = await _score(
            session,
            job,
            member,
            seed=f"stranger-{index}",
            config_version="1.0.0",
            finished_at=FINISHED + timedelta(minutes=30 + index),
        )
        jobs.append(job.job_id)
        theirs.append(trial.trial_id)
    await drain_score_queue(session)
    assert set(theirs) <= set((await _board(session, dataset, group)).trial_ids)
    await _watch(client, _dataset_url(dataset, group), READER)

    await _launch(api_app, session, "dataset", dataset)

    (analysis,) = await _analyses(session)
    named = await session.scalars(
        sa.select(AnalysisJob.job_id).where(
            AnalysisJob.analysis_id == analysis.analysis_id
        )
    )
    assert not set(jobs) & set(named)


async def test_an_inactive_watcher_starts_nothing(client, session, users, api_app):
    """A watch outlives its owner's account being turned off, but spends nothing."""
    await _set_up_plugin(client)
    benchmark, _, _, group = await _watched_run(client, session)
    await session.execute(
        sa.update(User).where(User.user_id == OWNER).values(is_active=False)
    )
    await session.flush()

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []
    assert (await _row(session, group)).launched_digest is None


async def test_two_last_jobs_committing_together_ask_once(isolated_engine) -> None:
    """Each of two commits would read the other job as running and neither would ask;
    with the lock the second waits for the first and reads it finished."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, is_active=True))
    async with sessions() as session, session.begin():
        benchmark, tasks = await _benchmark(session, 2)
        run = await _run_group(session, benchmark, tasks)
        group = LeaderboardGroup(
            custom_benchmark_id=benchmark.benchmark_id,
            group_id=uuid4(),
            kind="benchmark",
            position=0,
            definition={},
        )
        session.add(group)
        await session.flush()
        session.add(WatchedGroup(group_row_id=group.id, watched_by=OWNER))
        jobs = []
        for task in tasks:
            job, _ = await _trial(session, run, task)
            job.status = RunStatus.RUNNING
            await _slot(session, run, task, job)
            jobs.append(job)
    owner = ("benchmark", benchmark.benchmark_id)
    families = {(task.org, task.name) for task in tasks}

    async def finish(job_session, job):  # noqa: ANN001, ANN202
        """Finish *job* and ask, leaving the transaction open as a drain does."""
        await job_session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        # `before_commit` (`db/session.py:171`) projects the change before any ask, so
        # a commit takes its families before its run turns.
        await project_pending(job_session)
        return await finished_watched_owners(job_session, families, {job.job_id})

    async with sessions() as first, sessions() as second:
        assert await finish(first, jobs[0]) == []
        waiting = asyncio.create_task(finish(second, jobs[1]))
        await asyncio.sleep(0.2)
        assert not waiting.done(), "the second commit read before the first finished"
        await first.commit()
        assert await waiting == [owner]
        await second.commit()


async def test_a_group_no_one_watches_starts_nothing(client, session, users, api_app):
    """Nothing changes for an owner who never turned watching on."""
    await _set_up_plugin(client)
    benchmark, _, _ = await _scored(session)
    await drain_score_queue(session)
    await _saved_group(client, session, benchmark)

    await _launch(api_app, session, "benchmark", benchmark.benchmark_id)

    assert await _analyses(session) == []
