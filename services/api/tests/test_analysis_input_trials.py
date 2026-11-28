"""A report is checked against the trials it recorded reading, so a later change to its
target's members neither reopens nor hides it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_analyses_api import GZIP, _report
from test_analysis_input_privacy import (
    ADMIN,
    EVERYONE,
    STRANGER,
    _make_private,
    _mark_trial_private,
    _publish,
    _readers,
    _regrade,
    _round,
    _shared_group,
)
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_custom_benchmark_rounds_api import _trial
from test_dataset_reads_api import (
    _run,
    _score,
    _stored_round,
    two_publications,  # noqa: F401 (fixture)
)
from test_group_void_rerun import _shared_job, _slots
from test_run_audience_keys import READER
from test_run_group_visibility import _add_local_regrade, _group_with_local_source

from ge_api.db.tables import (
    Analysis,
    AnalysisFile,
    AnalysisInputTrial,
    CanonicalDatasetTask,
    CompletedRound,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupJob,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services.analyses import record_input_trials
from ge_api.services.run_group_visibility import (
    group_trial_data_readable_to,
    shared_analysis,
)
from ge_api.services.visibility import trial_readable_to
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

ADMIN_PRINCIPAL = Principal(user_id=ADMIN, role=Role.ADMIN)


async def _admin_opens_group(session, group_id: UUID) -> bool:
    """Whether the admin can open every trial behind the group's page now."""
    return bool(
        await session.scalar(
            sa.select(group_trial_data_readable_to(ADMIN_PRINCIPAL)).where(
                RunGroup.group_id == group_id
            )
        )
    )


async def _listers(client, query: str, analysis_id: str) -> set[str]:
    """The users whose list of the target's reports includes *analysis_id*."""
    seen = set()
    for user in EVERYONE:
        listed = await client.get(f"/analyses?{query}", headers=as_user(user))
        assert listed.status_code == 200, (user, listed.text)
        if analysis_id in {row["analysis_id"] for row in listed.json()}:
            seen.add(user)
    return seen


async def _second_attempt(session, member_id: UUID) -> UUID:
    """Another trial of a round member's job that is not a member, as a retried
    attempt the round did not pick leaves behind."""
    member = await session.get(Trial, member_id)
    assert member is not None
    values = {
        attr.key: getattr(member, attr.key)
        for attr in sa.inspect(Trial).mapper.column_attrs
    }
    values.update(trial_id=uuid4(), trial_name=f"{member.trial_name}-retry")
    session.add(Trial(**values))
    await session.commit()
    return values["trial_id"]


async def _scored_sibling(session, member_id: UUID, task_id: UUID) -> UUID:
    """A scored trial of a round member's job on *task_id*, outside the round's dataset,
    counted in the job's inventory, as when a job ran more than the dataset's tasks."""
    member = await session.get(Trial, member_id)
    task = await session.get(Task, task_id)
    assert member is not None and task is not None
    values = {
        attr.key: getattr(member, attr.key)
        for attr in sa.inspect(Trial).mapper.column_attrs
    }
    values.update(
        trial_id=uuid4(),
        trial_name=f"{member.trial_name}-{task.name}",
        task_id=task.task_id,
        task_name=task.name,
        task_digest=task.digest,
    )
    session.add(Trial(**values))
    await session.execute(
        sa.update(Job)
        .where(Job.job_id == member.job_id)
        .values(
            n_total_trials=Job.n_total_trials + 1,
            n_completed_trials=Job.n_completed_trials + 1,
        )
    )
    await session.flush()
    for reward in await session.scalars(
        sa.select(TrialReward).where(TrialReward.trial_id == member_id)
    ):
        session.add(
            TrialReward(
                **{
                    attr.key: getattr(reward, attr.key)
                    for attr in sa.inspect(TrialReward).mapper.column_attrs
                }
                | {"trial_id": values["trial_id"]}
            )
        )
    await session.commit()
    return values["trial_id"]


async def test_a_group_report_keeps_hiding_once_its_since_private_input_is_replaced(
    client, session, users, tmp_path: Path
) -> None:
    """An input that turns private after the write keeps the report from the admin and
    the share readers, also once a readable regrade replaces it and the page reopens."""
    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    regrade, trial = await _add_local_regrade(session, task, source, owner_only=False)
    await session.commit()
    group_id, trial_id = group.group_id, trial.trial_id
    replaced_at = regrade.submitted_at + timedelta(seconds=2)
    published = await _publish(client, f"group_id={group_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert await _readers(client, analysis_id) == set(EVERYONE)

    await _mark_trial_private(session, trial_id)
    assert await _readers(client, analysis_id) == {USER}
    await session.refresh(task)
    await session.refresh(source)
    await _add_local_regrade(
        session, task, source, owner_only=False, submitted_at=replaced_at
    )
    await session.commit()
    assert await _admin_opens_group(session, group_id)
    assert await _readers(client, analysis_id) == {USER}


async def test_a_private_trial_the_group_gains_after_the_write_hides_no_report(
    client, session, users, tmp_path: Path
) -> None:
    """A private regrade added after the report was written is one it never read, so
    the admin keeps the report though the group page now refuses them."""
    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    await session.commit()
    group_id = group.group_id
    published = await _publish(client, f"group_id={group_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    before = await _readers(client, analysis_id)
    assert before == set(EVERYONE)

    await session.refresh(task)
    await session.refresh(source)
    await _add_local_regrade(session, task, source, owner_only=True)
    await session.commit()
    assert not await _admin_opens_group(session, group_id)
    assert await _readers(client, analysis_id) == before


async def test_a_round_report_hides_over_a_private_attempt_it_read_beyond_the_members(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A round report reads every trial of its member jobs, as staging does, so a
    non-member attempt turning private hides it from anyone who cannot open it."""
    round_id, _job_id = await _round(session, two_publications["alpha"])
    row = await session.get(CompletedRound, round_id)
    assert row is not None
    attempt = await _second_attempt(session, row.member_trial_ids[0])
    assert attempt not in row.member_trial_ids
    published = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert {ADMIN, STRANGER} <= await _readers(client, analysis_id)

    await _mark_trial_private(session, attempt)
    assert not {ADMIN, STRANGER} & await _readers(client, analysis_id)


async def test_the_board_links_the_newest_round_report_whose_recorded_trials_are_public(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """One board build serves every viewer, so a newer report whose recorded sibling
    trial turned private is skipped for the older one, which read only public trials."""
    round_id, _job_id = await _round(session, two_publications["alpha"])
    row = await session.get(CompletedRound, round_id)
    assert row is not None
    older = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert older.status_code == 201, older.text
    elsewhere = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id).where(
            CanonicalDatasetTask.dataset_id == two_publications["beta"]
        )
    )
    sibling = await _scored_sibling(session, row.member_trial_ids[0], elsewhere)
    newer = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert newer.status_code == 201, newer.text
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == UUID(newer.json()["analysis_id"]))
        .values(created_at=Analysis.created_at + timedelta(minutes=5))
    )
    await session.commit()

    async def linked() -> str:
        """The report the board's completed round links, as a stranger reads it."""
        board = await client.get(
            f"/datasets/{two_publications['alpha']}/leaderboard",
            headers=as_user(READER),
        )
        assert board.status_code == 200, board.text
        return board.json()["items"][0]["latest_analysis_id"]

    assert await linked() == newer.json()["analysis_id"]
    await _mark_trial_private(session, sibling)
    assert await linked() == older.json()["analysis_id"]


async def test_the_board_drops_a_report_that_recorded_nothing_over_a_private_member(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A later run refills a private member's slot, so the round stays complete, and
    until the sweep a report that recorded nothing is checked on the round's members."""
    round_id, _job_id = await _round(session, two_publications["alpha"])
    row = await session.get(CompletedRound, round_id)
    assert row is not None
    member_id = row.member_trial_ids[0]
    published = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    await session.execute(
        sa.delete(AnalysisInputTrial).where(
            AnalysisInputTrial.analysis_id == UUID(analysis_id)
        )
    )
    member = await session.get(Trial, member_id, populate_existing=True)
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    refill = await _run(session, task, status=RunStatus.SUCCEEDED)
    await _score(
        session,
        refill,
        task,
        seed="refill",
        config_version="1.0.0",
        finished_at=member.finished_at + timedelta(minutes=1),
    )
    await session.commit()

    async def linked() -> str | None:
        """The report the board's completed round links, as a stranger reads it."""
        board = await client.get(
            f"/datasets/{two_publications['alpha']}/leaderboard",
            headers=as_user(READER),
        )
        assert board.status_code == 200, board.text
        return board.json()["items"][0]["latest_analysis_id"]

    assert await linked() == analysis_id
    await _mark_trial_private(session, member_id)
    assert await linked() is None


async def test_a_private_trial_the_round_gains_after_the_write_hides_no_report(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A refill the sweep makes a member after the report was written is one it never
    read, so the report keeps its readers once that refill turns private."""
    round_id, _job_id = await _round(session, two_publications["alpha"])
    row = await session.get(CompletedRound, round_id)
    assert row is not None
    member_id = row.member_trial_ids[0]
    published = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    before = await _readers(client, analysis_id)
    assert ADMIN in before

    member = await session.get(Trial, member_id, populate_existing=True)
    assert member is not None
    task = await session.get(Task, member.task_id)
    assert task is not None
    refill_run = await _run(session, task, status=RunStatus.SUCCEEDED)
    refill = await _score(
        session,
        refill_run,
        task,
        seed="refill",
        config_version="1.0.0",
        finished_at=member.finished_at + timedelta(minutes=1),
    )
    round_row = await session.get(CompletedRound, round_id, populate_existing=True)
    assert round_row is not None
    round_row.member_trial_ids = [
        refill.trial_id if trial_id == member_id else trial_id
        for trial_id in round_row.member_trial_ids
    ]
    await session.commit()
    await _mark_trial_private(session, refill.trial_id)
    assert await _readers(client, analysis_id) == before


async def test_an_upload_at_an_older_round_revision_is_refused_and_records_nothing(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """The round keeps only its current members, so an upload naming an older revision
    cannot record what it read and is refused before its body is stored."""
    stored = await _stored_round(session, two_publications["alpha"])
    await session.execute(
        sa.update(CompletedRound)
        .where(CompletedRound.round_id == stored.round_id)
        .values(revision=2, membership_digest="sha256:" + "b" * 64)
    )
    await session.commit()
    # Not a gzip stream: had the route read the body first, it would answer 422.
    late = await client.post(
        f"/rounds/{stored.round_id}/analyses?producer=run-analysis&revision=1",
        content=b"not a gzip stream",
        headers={**as_user(USER), "content-type": "application/gzip"},
    )

    assert late.status_code == 409, late.text
    assert late.json()["detail"] == (
        f"round {stored.round_id} cannot check revision 1; "
        "upload against its current revision 2"
    )
    for table in (Analysis, AnalysisFile, AnalysisInputTrial):
        assert await session.scalar(sa.select(sa.func.count()).select_from(table)) == 0


async def test_a_report_written_before_inputs_were_recorded_keeps_the_member_check(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A report with no recorded inputs, like every one written before the table, is
    still checked against its round's current members."""
    round_id, _job_id = await _round(session, two_publications["alpha"])
    row = await session.get(CompletedRound, round_id)
    assert row is not None
    member = row.member_trial_ids[0]
    published = await _publish(client, f"round={round_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    await session.execute(
        sa.delete(AnalysisInputTrial).where(
            AnalysisInputTrial.analysis_id == UUID(analysis_id)
        )
    )
    await session.commit()
    assert ADMIN in await _readers(client, analysis_id)

    await _mark_trial_private(session, member)
    assert ADMIN not in await _readers(client, analysis_id)


@pytest.mark.parametrize("kind", ["group", "job"])
async def test_a_group_or_job_report_written_before_inputs_were_recorded_hides(
    client, session, users, tmp_path: Path, kind: str
) -> None:
    """A group or jobs report with no recorded inputs is checked against its target's
    trials now: it leaves the list, the report and its files once one turns private."""
    group_id, job_id = await _shared_group(session)
    query = f"group_id={group_id}" if kind == "group" else f"job_id={job_id}"
    published = await _publish(client, query, USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    await session.execute(
        sa.delete(AnalysisInputTrial).where(
            AnalysisInputTrial.analysis_id == UUID(analysis_id)
        )
    )
    await session.commit()
    assert await _listers(client, query, analysis_id) == set(EVERYONE)
    assert await _readers(client, analysis_id) == set(EVERYONE)

    trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job_id)
    )
    assert trial_id is not None
    await _mark_trial_private(session, trial_id)
    assert await _listers(client, query, analysis_id) == {USER}
    assert await _readers(client, analysis_id) == {USER}


@pytest.mark.parametrize("kind", ["group", "round", "job"])
async def test_a_report_whose_recorded_trial_is_gone_hides_from_every_reader(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
    kind: str,
) -> None:
    """For every target kind a recorded trial with no row left fails closed, so the
    report and its entry in the target's list hide from all but a group's submitter."""
    group_id, group_job_id = await _shared_group(session)
    round_id, _member_job_id = await _round(session, two_publications["alpha"])
    target, query = {
        "group": (f"group_id={group_id}", f"group_id={group_id}"),
        "round": (f"round={round_id}", f"round_id={round_id}"),
        "job": (f"job_id={group_job_id}", f"job_id={group_job_id}"),
    }[kind]
    published = await _publish(client, target, USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert await _listers(client, query, analysis_id) == set(EVERYONE)
    assert await _readers(client, analysis_id) == set(EVERYONE)

    session.add(AnalysisInputTrial(analysis_id=UUID(analysis_id), trial_id=uuid4()))
    await session.commit()
    expected = {USER} if kind == "group" else set()
    assert await _listers(client, query, analysis_id) == expected
    assert await _readers(client, analysis_id) == expected


@pytest.mark.parametrize("gains_trial", [False, True], ids=["trialless", "gains-trial"])
async def test_a_recorded_group_report_hides_once_its_trialless_run_turns_private(
    client, session, users, tmp_path: Path, gains_trial: bool
) -> None:
    """No recorded trial names a group's run that had no trial at the write, so it is
    checked as it is now, even once it holds one, and going private hides the report."""
    benchmark, tasks = await _custom_benchmark(session, count=2)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    for task in tasks:
        task.visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    await _shared_job(session, group, tasks[0], rewards=(0.5,), voids=0)
    running = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=USER,
        task_id=tasks[1].task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(running)
    await session.flush()
    session.add(
        RunGroupJob(
            group_id=group.group_id, task_id=tasks[1].task_id, job_id=running.job_id
        )
    )
    await _slots(session, group, tasks[1], running, 1)
    await session.commit()
    group_id, running_id = group.group_id, running.job_id
    published = await _publish(client, f"group_id={group_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    recorded = sa.select(sa.func.count()).where(
        AnalysisInputTrial.analysis_id == UUID(analysis_id)
    )
    assert await session.scalar(recorded) == 1
    assert await _readers(client, analysis_id) == set(EVERYONE)

    if gains_trial:
        # The run finishes after the write, so the report recorded none of its trials.
        await session.refresh(group)
        await session.refresh(tasks[1])
        session.add(Job(job_id=running_id, harbor_payload={}))
        await session.flush()
        _, gained = await _trial(session, group, tasks[1], member=False)
        gained.job_id = running_id
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == running_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        await session.commit()
    await _make_private(session, running_id)
    assert await _readers(client, analysis_id) == {USER}


@pytest.mark.parametrize("kind", ["group", "job"])
async def test_a_share_stops_once_a_trial_the_report_recorded_turns_private(
    client, session, users, tmp_path: Path, kind: str
) -> None:
    """`shared_analysis` itself stops sharing a group or jobs report with a reader who
    cannot open a trial it recorded; over HTTP `analysis_facts` refuses that first."""
    group_id, job_id = await _shared_group(session)
    target = f"group_id={group_id}" if kind == "group" else f"job_id={job_id}"
    published = await _publish(client, target, USER, tmp_path)
    assert published.status_code == 201, published.text
    shared = sa.select(shared_analysis(Principal(user_id=READER, role=Role.LAB))).where(
        Analysis.analysis_id == UUID(published.json()["analysis_id"])
    )
    assert await session.scalar(shared)

    trial_id = await session.scalar(
        sa.select(Trial.trial_id).where(Trial.job_id == job_id).limit(1)
    )
    await _mark_trial_private(session, trial_id)
    assert not await session.scalar(shared)


async def test_a_report_over_a_trial_whose_job_was_deleted(
    client, session, users, tmp_path: Path
) -> None:
    """Deleting a job sets its trials' `job_id` NULL and keeps the rows, which stay
    readable, so the recorded check does not count the trial as gone."""
    _source_id, job_id, trial_id = await _regrade(session, private_source=False)
    published = await _publish(client, f"job_id={job_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert {USER, ADMIN} <= await _readers(client, analysis_id)

    await session.execute(
        sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
    )
    await session.commit()
    orphaned = sa.select(sa.func.count()).where(
        Trial.trial_id == trial_id, Trial.job_id.is_(None)
    )
    assert await session.scalar(orphaned) == 1
    for who in (
        ADMIN_PRINCIPAL,
        Principal(user_id=USER, role=Role.CONTRIBUTOR),
        Principal(user_id=READER, role=Role.LAB),
    ):
        reads = sa.select(sa.func.count()).where(
            Trial.trial_id == trial_id, trial_readable_to(who)
        )
        assert await session.scalar(reads) == 1, who.user_id
    # The delete cascades `analysis_jobs`, and main reads a jobs report naming no job
    # to admins alone (ticket jobs-report-after-job-delete); the admin still reads it.
    assert ADMIN in await _readers(client, analysis_id)


async def test_recording_more_trials_than_one_statement_can_bind_records_them_all(
    client, session, users, tmp_path: Path
) -> None:
    """asyncpg binds at most 32,767 parameters to one statement, so recording names
    its trials in one array and a report reading 32,768 of them keeps every row."""
    group_id, _job_id = await _shared_group(session)
    published = await _publish(client, f"group_id={group_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = UUID(published.json()["analysis_id"])
    named = [uuid4() for _ in range(32_768)]

    await record_input_trials(session, analysis_id, named)
    await session.commit()

    recorded = sa.select(sa.func.count()).where(
        AnalysisInputTrial.analysis_id == analysis_id
    )
    assert await session.scalar(recorded) == len(named)


async def _follow_up(client, session, tmp_path: Path) -> tuple[str, str, UUID]:
    """USER's report over a group and a follow-up over another naming it as its previous
    report, as a launch writes it; returns both ids and the first group's job."""
    first_group, first_job = await _shared_group(session)
    second_group, _job = await _shared_group(session)
    source = await _publish(client, f"group_id={first_group}", USER, tmp_path)
    follow_up = await _publish(client, f"group_id={second_group}", USER, tmp_path)
    assert source.status_code == follow_up.status_code == 201, follow_up.text
    source_id, follow_up_id = (
        source.json()["analysis_id"],
        follow_up.json()["analysis_id"],
    )
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == UUID(follow_up_id))
        .values(previous_analysis_id=UUID(source_id))
    )
    await session.commit()
    return source_id, follow_up_id, first_job


async def test_a_follow_up_is_read_by_each_reader_of_its_previous_report(
    client, session, users, tmp_path: Path
) -> None:
    """A reader who can read the previous report keeps its follow-up."""
    source_id, follow_up_id, _job = await _follow_up(client, session, tmp_path)

    assert await _readers(client, source_id) == set(EVERYONE)
    assert await _readers(client, follow_up_id) == set(EVERYONE)


async def test_a_follow_up_hides_once_its_previous_report_reads_a_private_run(
    client, session, users, tmp_path: Path
) -> None:
    """A follow-up holds its previous report's recommendations, so once that report's
    run turns private the follow-up is read only by those who still read that report."""
    source_id, follow_up_id, first_job = await _follow_up(client, session, tmp_path)

    await _make_private(session, first_job)

    assert await _readers(client, source_id) == {USER}
    assert await _readers(client, follow_up_id) == {USER}


async def test_deleting_predecessor_clears_follow_up_link_and_keeps_access_unchanged(
    client,
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An admissible RUN_GROUP -> RUN_GROUP follow-up created through launch_plugin_run
    is born public_inputs=False; deleting its predecessor clears the link, keeps the
    report, and leaves launcher/admin 200 and another signed-in reader 404 unchanged."""
    from ge_api.analysis_targets import AnalysisStatus, PluginLaunch
    from ge_api.db.tables import PluginSettings, UserCredential, UserPluginPick
    from ge_api.services import plugin_runs
    from ge_api.services.bundles import archive_dir
    from ge_core.models.credential import CredentialKind, CredentialProvider
    from ge_core.run_plugins import DEFAULT_ROLE

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """Admit every model for the selected credential in this launch test."""
        return {}

    monkeypatch.setattr(plugin_runs, "validate_models_for_selected_credential", admit)

    first_group, _first_job = await _shared_group(session)
    second_group, _second_job = await _shared_group(session)
    source_dir = tmp_path / "source-report"
    source_dir.mkdir()
    (source_dir / "SUMMARY.md").write_text("# Summary\n")
    (source_dir / "recommendations.json").write_text('{"suggestions": []}\n')
    source = await client.post(
        f"/analyses?group_id={first_group}&producer=run-analysis@0.19.0",
        content=archive_dir(source_dir),
        headers={**as_user(USER), **GZIP},
    )
    assert source.status_code == 201, source.text
    source_id = source.json()["analysis_id"]

    cred = UserCredential(
        user_id=USER,
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="agy-followup-test",
        secret_ref=f"file:{uuid4().hex}",
        fingerprint=f"fp-{uuid4().hex}",
        hint="auth.json",
    )
    session.add(cred)
    await session.flush()
    session.add(
        PluginSettings(
            plugin="run-analysis",
            launch=PluginLaunch.EVERYONE,
            updated_by=ADMIN,
        )
    )
    await session.flush()
    session.add(
        UserPluginPick(
            user_id=USER,
            plugin="run-analysis",
            role=DEFAULT_ROLE,
            agent="antigravity-cli",
            model="gemini-4-argon",
            credential_id=cred.credential_id,
        )
    )
    await session.commit()

    launched = await client.post(
        "/analyses/launch",
        json={"group_id": str(second_group), "previous_analysis_id": source_id},
        headers=as_user(USER),
    )
    assert launched.status_code == 201, launched.text
    follow_up_id = launched.json()["analysis_id"]

    # Finish the follow-up so deleting its predecessor is allowed.
    source_row = await session.get(Analysis, UUID(source_id))
    assert source_row is not None
    await session.execute(
        sa.update(Analysis)
        .where(Analysis.analysis_id == UUID(follow_up_id))
        .values(
            status=AnalysisStatus.READY,
            manifest_digest=source_row.manifest_digest,
            file_count=1,
            unpacked_bytes=16,
        )
    )
    await session.commit()

    before_row = await session.get(Analysis, UUID(follow_up_id), populate_existing=True)
    assert before_row is not None
    assert before_row.previous_analysis_id == UUID(source_id)
    assert before_row.public_inputs is False

    for actor, expected in ((USER, 200), (ADMIN, 200), (STRANGER, 404)):
        read = await client.get(f"/analyses/{follow_up_id}", headers=as_user(actor))
        assert read.status_code == expected, (actor, read.status_code, read.text)

    preview = await client.post(
        f"/analyses/{source_id}/delete/preview", headers=as_user(USER)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["cleared_followups"] == 1
    deleted = await client.post(
        f"/analyses/{source_id}/delete",
        json={"preview_token": preview.json()["preview_token"]},
        headers=as_user(USER),
    )
    assert deleted.status_code == 200, deleted.text

    after_row = await session.get(Analysis, UUID(follow_up_id), populate_existing=True)
    assert after_row is not None
    assert after_row.status == AnalysisStatus.READY
    assert after_row.previous_analysis_id is None
    assert after_row.public_inputs is False

    for actor, expected in ((USER, 200), (ADMIN, 200), (STRANGER, 404)):
        read = await client.get(f"/analyses/{follow_up_id}", headers=as_user(actor))
        assert read.status_code == expected, (actor, read.status_code, read.text)


async def _recorded(session, analysis_id: UUID) -> set[UUID]:
    """The trials the report recorded reading."""
    return set(
        await session.scalars(
            sa.select(AnalysisInputTrial.trial_id).where(
                AnalysisInputTrial.analysis_id == analysis_id
            )
        )
    )


async def test_a_jobs_upload_records_every_trial_of_its_job(
    client, session, users, tmp_path: Path
) -> None:
    """A jobs report records its job's trials when it is published, as group and round
    reports record theirs, so its read check uses them from then on."""
    _group_id, job_id = await _shared_group(session)
    trials = set(
        await session.scalars(sa.select(Trial.trial_id).where(Trial.job_id == job_id))
    )
    published = await _publish(client, f"job_id={job_id}", USER, tmp_path)
    assert published.status_code == 201, published.text

    recorded = await _recorded(session, UUID(published.json()["analysis_id"]))
    assert trials
    assert recorded == trials


async def test_a_private_regrade_superseded_while_the_upload_streams_still_counts(
    client, session, users, tmp_path: Path
) -> None:
    """A private regrade in the group as the upload starts stays recorded and keeps the
    report its writer's alone, though a later regrade supersedes it mid-stream."""
    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    regrade, private = await _add_local_regrade(session, task, source, owner_only=True)
    await session.commit()
    group_id, private_id = group.group_id, private.trial_id
    later = regrade.submitted_at + timedelta(seconds=2)
    body = _report(tmp_path / "report")

    async def streamed() -> AsyncIterator[bytes]:
        """Half the report, then a public regrade that supersedes the private one."""
        yield body[: len(body) // 2]
        await session.refresh(task)
        await session.refresh(source)
        await _add_local_regrade(
            session, task, source, owner_only=False, submitted_at=later
        )
        await session.commit()
        yield body[len(body) // 2 :]

    published = await client.post(
        f"/analyses?group_id={group_id}&producer=run-analysis",
        content=streamed(),
        headers={**as_user(USER), **GZIP},
    )
    assert published.status_code == 201, published.text

    analysis_id = UUID(published.json()["analysis_id"])
    row = await session.get(Analysis, analysis_id)
    assert row is not None
    assert private_id in await _recorded(session, analysis_id)
    assert row.owner_only
