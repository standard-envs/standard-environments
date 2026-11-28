"""A report holds nothing its reader could not open: the write refusal, the private
stamp and the read check over a run group's, a round's and named jobs' trials."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_analyses_api import GZIP, _job, _report
from test_custom_benchmark_rounds_api import ADMIN, STRANGER
from test_custom_benchmark_rounds_api import _benchmark as _custom_benchmark
from test_custom_benchmark_rounds_api import _group as _custom_group
from test_dataset_reads_api import (
    _stored_round,
    two_publications,  # noqa: F401 (fixture)
)
from test_group_void_rerun import _shared_job
from test_run_audience_keys import READER
from test_run_group_visibility import _add_local_regrade, _group_with_local_source

from ge_api.db.tables import (
    Analysis,
    AnalysisInputTrial,
    AnalysisSource,
    CompletedRound,
    JobSubmission,
    RunGroup,
    Trial,
)
from ge_api.services.analyses import analysis_facts
from ge_api.services.run_group_visibility import group_trial_data_readable_to
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

EVERYONE = (USER, READER, STRANGER, ADMIN)


async def _make_private(session, job_id: UUID) -> None:
    """Turn a run owner-only as `trial_analysis` does to its config, with every trial
    marked the way the re-ingest upsert then records it."""
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    job.harbor_job_config = {**job.harbor_job_config, "owner_only": True}
    await session.execute(
        sa.update(Trial).where(Trial.job_id == job_id).values(owner_only=True)
    )
    await session.commit()


async def _mark_trial_private(session, trial_id: UUID) -> None:
    """Record one trial owner-only, as ingest does for a regrade of a private run."""
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trial_id).values(owner_only=True)
    )
    await session.commit()


async def _purge(session, job_id: UUID) -> None:
    """Stamp the run purged, as `run_purge` does once its files are deleted."""
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None
    job.purged_at = datetime.now(UTC)
    await session.commit()


async def _shared_group(session) -> tuple[UUID, UUID]:
    """USER's group on a published benchmark, which READER reads as a share, and its
    one source run."""
    benchmark, tasks = await _custom_benchmark(session, count=1)
    benchmark.visibility = "public"
    benchmark.published_at = datetime.now(UTC)
    benchmark.published_by = ADMIN
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _custom_group(session, benchmark, tasks, submitted_by=USER)
    job, _trials, _voids, _slots = await _shared_job(
        session, group, tasks[0], rewards=(0.5,), voids=0
    )
    await session.commit()
    return group.group_id, job.job_id


async def _round(session, dataset_id: UUID) -> tuple[UUID, UUID]:
    """A stored round of the dataset and the run behind its first member trial."""
    stored = await _stored_round(session, dataset_id)
    row = await session.get(CompletedRound, stored.round_id)
    assert row is not None
    trial = await session.get(Trial, row.member_trial_ids[0])
    assert trial is not None
    return row.round_id, trial.job_id


async def _regrade(session, *, private_source: bool) -> tuple[UUID, UUID, UUID]:
    """USER's regrade of a run, with the source run, regrade job and regrade trial ids;
    a private source leaves the regrade's config public but its trial owner-only."""
    _group, task, source_job, source, _voids = await _group_with_local_source(
        session, rewards=(0.9,), void_count=0
    )
    regrade, trial = await _add_local_regrade(
        session, task, source, owner_only=private_source
    )
    await session.commit()
    ids = source_job.job_id, regrade.job_id, trial.trial_id
    if private_source:
        await _make_private(session, ids[0])
    return ids


async def _publish(client, target: str, user: str, root: Path):
    """Upload a report on *target* (a group, a round or a job) as *user*."""
    path = (
        f"/rounds/{target.removeprefix('round=')}/analyses?producer=run-analysis"
        if target.startswith("round=")
        else f"/analyses?{target}&producer=run-analysis"
    )
    return await client.post(
        path,
        content=_report(root / uuid4().hex),
        headers={**as_user(user), **GZIP},
    )


async def _readers(client, analysis_id: str) -> set[str]:
    """The users who open the report and its summary file."""
    seen = set()
    for user in EVERYONE:
        url = f"/analyses/{analysis_id}"
        opened = await client.get(url, headers=as_user(user))
        summary = await client.get(
            f"{url}/files/content?path=SUMMARY.md", headers=as_user(user)
        )
        assert opened.status_code in (200, 404), opened.text
        assert summary.status_code == opened.status_code, (user, summary.text)
        if opened.status_code == 200:
            seen.add(user)
    return seen


async def test_a_writer_is_refused_a_report_over_a_trial_they_cannot_open(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """An admin, and a contributor on a round, may not publish over another user's
    private run; the refusal is the 404 an unreadable target gives."""
    group_id, group_job_id = await _shared_group(session)
    await _make_private(session, group_job_id)
    round_id, member_job_id = await _round(session, two_publications["alpha"])
    await _make_private(session, member_job_id)
    _source_id, regrade_id, _trial_id = await _regrade(session, private_source=True)
    targets = (
        f"group_id={group_id}",
        f"round={round_id}",
        f"job_id={regrade_id}",
    )

    for target in targets:
        refused = await _publish(client, target, ADMIN, tmp_path)
        assert refused.status_code == 404, (target, refused.text)
    contributor = await _publish(client, targets[1], STRANGER, tmp_path)
    assert contributor.status_code == 404, contributor.text
    for target in targets:
        own = await _publish(client, target, USER, tmp_path)
        assert own.status_code == 201, (target, own.text)


async def test_a_report_over_a_private_run_is_its_writers_alone_after_a_purge(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """The owner of a private input may publish over it, and the report is stamped
    theirs alone: no admin, share reader or round reader opens it, purged or not."""
    group_id, group_job_id = await _shared_group(session)
    await _make_private(session, group_job_id)
    round_id, member_job_id = await _round(session, two_publications["alpha"])
    await _make_private(session, member_job_id)
    _source_id, regrade_id, _trial_id = await _regrade(session, private_source=True)
    published = {}
    for run_id, target in (
        (group_job_id, f"group_id={group_id}"),
        (member_job_id, f"round={round_id}"),
        (regrade_id, f"job_id={regrade_id}"),
    ):
        response = await _publish(client, target, USER, tmp_path)
        assert response.status_code == 201, (target, response.text)
        published[run_id] = response.json()["analysis_id"]

    for analysis_id in published.values():
        assert await _readers(client, analysis_id) == {USER}
        stamped = await session.get(Analysis, UUID(analysis_id), populate_existing=True)
        assert stamped is not None and stamped.owner_only is True
    for run_id, analysis_id in published.items():
        await _purge(session, run_id)
        assert await _readers(client, analysis_id) == {USER}


async def test_a_group_report_over_a_private_regrade_stays_hidden_once_replaced(
    client, session, users, tmp_path: Path
) -> None:
    """A readable regrade outranking the private one reopens the group page, but the
    report over the private one stays its writer's, also after that run is purged."""
    group, task, _source_job, source, _voids = await _group_with_local_source(session)
    private_regrade, _trial = await _add_local_regrade(
        session, task, source, owner_only=True
    )
    await session.commit()
    group_id, private_id = group.group_id, private_regrade.job_id
    replaced_at = private_regrade.submitted_at + timedelta(seconds=2)
    published = await _publish(client, f"group_id={group_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert await _readers(client, analysis_id) == {USER}

    await session.refresh(task)
    await session.refresh(source)
    await _add_local_regrade(
        session, task, source, owner_only=False, submitted_at=replaced_at
    )
    await session.commit()
    reader = Principal(user_id=READER, role=Role.LAB)
    assert await session.scalar(
        sa.select(group_trial_data_readable_to(reader)).where(
            RunGroup.group_id == group_id
        )
    )
    assert await _readers(client, analysis_id) == {USER}

    await _purge(session, private_id)
    assert await _readers(client, analysis_id) == {USER}


async def test_a_report_whose_run_turns_private_hides_from_who_cannot_open_it(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """A report published over readable runs hides from each reader who can no longer
    open one of them once it turns private; its owner keeps reading it."""
    group_id, group_job_id = await _shared_group(session)
    round_id, member_job_id = await _round(session, two_publications["alpha"])
    source_id, regrade_id, regrade_trial_id = await _regrade(
        session, private_source=False
    )
    published = []
    for target in (
        f"group_id={group_id}",
        f"round={round_id}",
        f"job_id={regrade_id}",
    ):
        response = await _publish(client, target, USER, tmp_path)
        assert response.status_code == 201, (target, response.text)
        published.append(response.json()["analysis_id"])
    group_report, round_report, job_report = published
    assert {ADMIN, READER} <= await _readers(client, group_report)
    assert {ADMIN, STRANGER} <= await _readers(client, round_report)
    assert ADMIN in await _readers(client, job_report)

    await _make_private(session, group_job_id)
    await _make_private(session, member_job_id)
    await _make_private(session, source_id)
    await _mark_trial_private(session, regrade_trial_id)

    for analysis_id in published:
        assert await _readers(client, analysis_id) == {USER}


async def test_a_saved_comparison_hides_from_its_admin_once_a_source_reads_private(
    client, session, users, tmp_path: Path
) -> None:
    """A comparison saved over a readable report hides from the admin who launched it
    once that source's run turns private: it opens only while every source does."""
    source_id, regrade_id, regrade_trial_id = await _regrade(
        session, private_source=False
    )
    response = await _publish(client, f"job_id={regrade_id}", USER, tmp_path)
    assert response.status_code == 201, response.text
    source = await session.get(Analysis, UUID(response.json()["analysis_id"]))
    assert source is not None
    comparison = Analysis(
        target_kind="comparison",
        submitted_by=ADMIN,
        public_inputs=False,
        producer="run-analysis@0.4.0",
        status="ready",
        baseline_analysis_id=source.analysis_id,
        manifest_digest=source.manifest_digest,
        file_count=source.file_count,
        unpacked_bytes=source.unpacked_bytes,
    )
    session.add(comparison)
    await session.flush()
    session.add(
        AnalysisSource(
            analysis_id=comparison.analysis_id, source_analysis_id=source.analysis_id
        )
    )
    await session.commit()
    url = f"/analyses/{comparison.analysis_id}"
    assert (await client.get(url, headers=as_user(ADMIN))).status_code == 200

    await _make_private(session, source_id)
    await _mark_trial_private(session, regrade_trial_id)

    assert (await client.get(url, headers=as_user(ADMIN))).status_code == 404


async def test_a_private_run_whose_submitter_was_deleted_still_hides_its_report(
    client, session, users, tmp_path: Path
) -> None:
    """A run with no trials that turns private hides its report from an admin, also
    once deleting its submitter's account nulls the run's `submitted_by`."""
    job_id = (await _job(session, USER)).job_id
    published = await _publish(client, f"job_id={job_id}", USER, tmp_path)
    assert published.status_code == 201, published.text
    analysis_id = published.json()["analysis_id"]
    assert ADMIN in await _readers(client, analysis_id)

    await _make_private(session, job_id)
    assert ADMIN not in await _readers(client, analysis_id)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job_id)
        .values(submitted_by=None)
    )
    await session.commit()
    assert ADMIN not in await _readers(client, analysis_id)


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
async def test_a_purge_after_publish_hides_no_report_from_its_readers(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
    recorded: bool,
) -> None:
    """A purge deletes a run's files, not what was published over it: a report with
    no private input keeps every reader it had, recorded inputs or not."""
    group_id, group_job_id = await _shared_group(session)
    round_id, member_job_id = await _round(session, two_publications["alpha"])
    readers = {}
    for target, expected in (
        (f"group_id={group_id}", set(EVERYONE)),
        (f"round={round_id}", set(EVERYONE)),
        (f"job_id={group_job_id}", set(EVERYONE)),
    ):
        response = await _publish(client, target, USER, tmp_path)
        assert response.status_code == 201, (target, response.text)
        readers[response.json()["analysis_id"]] = expected
    if not recorded:
        # A report written before inputs were recorded is checked on its target.
        await session.execute(sa.delete(AnalysisInputTrial))
        await session.commit()
    for analysis_id, expected in readers.items():
        assert await _readers(client, analysis_id) == expected

    await _purge(session, group_job_id)
    await _purge(session, member_job_id)

    for analysis_id, expected in readers.items():
        assert await _readers(client, analysis_id) == expected


async def test_a_page_of_reports_checks_each_kinds_inputs_in_one_statement(
    client,
    session,
    users,
    two_publications,  # noqa: F811 (the imported fixture)
    tmp_path: Path,
) -> None:
    """The read check costs the same statements however many reports the page lists:
    one for recorded inputs, plus one per kind for reports that recorded none."""
    group_id, group_job_id = await _shared_group(session)
    round_id, _member_job_id = await _round(session, two_publications["alpha"])
    ids = []
    for target in (
        f"group_id={group_id}",
        f"round={round_id}",
        f"job_id={group_job_id}",
    ) * 2:
        response = await _publish(client, target, USER, tmp_path)
        assert response.status_code == 201, (target, response.text)
        ids.append(UUID(response.json()["analysis_id"]))
    by_id = {
        row.analysis_id: row
        for row in await session.scalars(
            sa.select(Analysis).where(Analysis.analysis_id.in_(ids))
        )
    }
    rows = [by_id[analysis_id] for analysis_id in ids]
    reader = Principal(user_id=ADMIN, role=Role.ADMIN)
    calls = 0
    execute = session.execute

    async def counted(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Count the statement, then run it; `scalars` runs through here too."""
        nonlocal calls
        calls += 1
        return await execute(*args, **kwargs)

    async def count(page: list[Analysis]) -> int:
        """The statements `analysis_facts` runs for *page*, each of them readable."""
        nonlocal calls
        calls = 0
        session.execute = counted
        try:
            facts = await analysis_facts(session, page, reader)
        finally:
            del session.execute
        assert set(facts.readable) == {row.analysis_id for row in page}
        return calls

    recorded = (await count(rows[:3]), await count(rows))
    await session.execute(
        sa.delete(AnalysisInputTrial).where(AnalysisInputTrial.analysis_id.in_(ids[3:]))
    )
    await session.commit()
    unrecorded, mixed = await count(rows[3:]), await count(rows)
    # Eight base reads (shares, jobs, trials, rounds, groups, owners, private jobs,
    # refinements) plus one for the recorded rows; reports that recorded none add one
    # per kind.
    assert recorded == (9, 9)
    assert (unrecorded, mixed) == (12, 12)
