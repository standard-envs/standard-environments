"""A board's new trials: those no report its reader may read has read yet, and which of
them that reader may send to an analysis."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_analyze_board import _boards, _scored
from test_analyze_board_public import _board, _dataset, _group, _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER, STRANGER
from test_dataset_reads_api import READER

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    AnalysisJob,
    CompletedRound,
    Trial,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services.leaderboard_groups import LEGACY_GROUP_ID
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.identity import Principal, Role

DIGEST = "sha256:" + "a" * 64
NOW = datetime(2026, 11, 1, tzinfo=UTC)


async def _report(
    session,  # noqa: ANN001
    trials: list[tuple[UUID, UUID]],
    *,
    by: str,
    kind: AnalysisTarget = AnalysisTarget.JOBS,
    group_id: UUID | None = None,
    round_id: UUID | None = None,
    status: AnalysisStatus = AnalysisStatus.READY,
    public_inputs: bool = True,
) -> Analysis:
    """A report by *by* that read these (trial, job) pairs, as its results record."""
    ready = status is AnalysisStatus.READY
    analysis = Analysis(
        analysis_id=uuid4(),
        target_kind=kind,
        group_id=group_id,
        round_id=round_id,
        round_revision=1 if round_id else None,
        producer="run-analysis@0.14.0",
        submitted_by=by,
        status=status,
        public_inputs=public_inputs,
        manifest_digest=DIGEST if ready else None,
        file_count=1 if ready else None,
        unpacked_bytes=1 if ready else None,
        ended_at=None if status is AnalysisStatus.QUEUED else NOW,
    )
    session.add(analysis)
    await session.flush()
    for position, (trial_id, job_id) in enumerate(trials):
        session.add(
            AnalysisAttempt(
                analysis_id=analysis.analysis_id,
                position=position,
                trial_id=trial_id,
                job_id=job_id,
            )
        )
        if kind is AnalysisTarget.JOBS:
            session.add(AnalysisJob(analysis_id=analysis.analysis_id, job_id=job_id))
    await session.flush()
    return analysis


async def _custom(client, benchmark, user=OWNER):  # noqa: ANN001, ANN202
    """The new trials of a benchmark's legacy group, as *user* reads them."""
    return await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/analyze/new-trials",
        params={"group_id": str(LEGACY_GROUP_ID)},
        headers=as_user(user),
    )


async def _public(client, dataset, group, user=READER):  # noqa: ANN001, ANN202
    """The new trials of a dataset group, as *user* reads them."""
    return await client.get(
        f"/datasets/{dataset}/analyze/new-trials",
        params={"group_id": str(group)},
        headers=as_user(user),
    )


async def _custom_board(session):  # noqa: ANN001, ANN202
    """A scored benchmark, its one stored board and each trial with its job."""
    benchmark, _, launch = await _scored(session)
    await drain_score_queue(session)
    [stored] = await _boards(session, benchmark)
    trials = [
        (trial_id, (await session.get(Trial, trial_id)).job_id)
        for trial_id in stored.trial_ids
    ]
    return benchmark, launch, trials


async def _public_board(session):  # noqa: ANN001, ANN202
    """A public dataset group's stored board, and its round's trials with their jobs."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members)
    trials = await _round(session, members)
    await drain_score_queue(session)
    assert await _board(session, dataset, group) is not None
    return dataset, group, trials


async def test_a_board_no_report_has_read_is_all_new(client, session, users) -> None:
    """Every counted trial is new, and its owner may send all of them to an analysis."""
    benchmark, _, trials = await _custom_board(session)

    read = await _custom(client, benchmark)

    assert read.status_code == 200, read.text
    assert sorted(read.json()["trial_ids"]) == sorted(str(t) for t, _ in trials)
    assert sorted(read.json()["launch_trial_ids"]) == sorted(str(t) for t, _ in trials)
    assert sorted(read.json()["launch_job_ids"]) == sorted(
        {str(job) for _, job in trials}
    )


async def test_a_run_group_report_reads_its_trials(client, session, users) -> None:
    """A report's attempts are what it read, so the rest stay new."""
    benchmark, launch, trials = await _custom_board(session)
    await _report(
        session,
        trials[:2],
        by=OWNER,
        kind=AnalysisTarget.RUN_GROUP,
        group_id=launch.group_id,
    )

    read = await _custom(client, benchmark)

    assert sorted(read.json()["trial_ids"]) == sorted(str(t) for t, _ in trials[2:])


async def test_a_jobs_report_reads_its_trials(client, session, users) -> None:
    """A jobs report, the kind this card launches, counts like any other."""
    benchmark, _, trials = await _custom_board(session)
    await _report(session, trials, by=OWNER)

    read = await _custom(client, benchmark)

    assert read.json() == {
        "trial_ids": [],
        "launch_job_ids": [],
        "launch_trial_ids": [],
    }


@pytest.mark.parametrize(("public_inputs", "left"), [(True, 1), (False, 2)])
async def test_a_round_report_reads_a_public_boards_trials(
    client, session, users, public_inputs, left
) -> None:
    """A public round's report counts for every reader of the round, and one that read
    a private run only for admins and its launcher."""
    dataset, group, trials = await _public_board(session)
    completed = CompletedRound(
        dataset_id=dataset,
        config_digest="test-config",
        round_pool="community",
        round_number=1,
        member_trial_ids=[trials[0][0]],
        membership_digest=DIGEST,
        completed_at=NOW,
    )
    session.add(completed)
    await session.flush()
    await _report(
        session,
        trials[:1],
        by=ADMIN,
        kind=AnalysisTarget.ROUND,
        round_id=completed.round_id,
        public_inputs=public_inputs,
    )

    read = await _public(client, dataset, group, user=STRANGER)

    assert read.status_code == 200, read.text
    assert len(read.json()["trial_ids"]) == left


@pytest.mark.parametrize(
    "status",
    [AnalysisStatus.QUEUED, AnalysisStatus.FAILED, AnalysisStatus.CANCELLED],
)
async def test_a_report_that_is_not_ready_reads_nothing(
    client, session, users, status
) -> None:
    """Attempts of an unfinished report say nothing about what it concluded."""
    benchmark, _, trials = await _custom_board(session)
    await _report(session, trials, by=OWNER, status=status)

    read = await _custom(client, benchmark)

    assert len(read.json()["trial_ids"]) == len(trials)


async def test_a_report_the_reader_cannot_read_leaves_its_trials_new(
    client, session, users
) -> None:
    """Coverage follows the report's read rule, so a count shows no private report."""
    dataset, group, trials = await _public_board(session)
    await _report(session, trials, by=READER)

    theirs = await _public(client, dataset, group, user=READER)
    other = await _public(client, dataset, group, user=STRANGER)

    assert theirs.status_code == other.status_code == 200, theirs.text
    assert theirs.json()["trial_ids"] == []
    assert len(other.json()["trial_ids"]) == len(trials)


async def test_only_the_readers_own_runs_can_be_sent_to_an_analysis(
    client, session, users
) -> None:
    """A launch names runs its launcher submitted, or any an admin reads, and a public
    board's reader learns no other person's job id."""
    dataset, group, trials = await _public_board(session)

    stranger = await _public(client, dataset, group, user=STRANGER)
    submitter = await _public(client, dataset, group, user=READER)
    admin = await _public(client, dataset, group, user=ADMIN)

    assert len(stranger.json()["trial_ids"]) == len(trials)
    assert stranger.json()["launch_job_ids"] == []
    assert stranger.json()["launch_trial_ids"] == []
    assert len(submitter.json()["launch_trial_ids"]) == len(trials)
    assert len(admin.json()["launch_job_ids"]) == len(trials)


async def test_an_admin_reads_no_new_trials_of_a_board_with_a_trial_they_cannot_open(
    client, session, users
) -> None:
    """A board covering an owner-only trial refuses an admin's read, so no trial the
    admin's launch would refuse is offered to them."""
    benchmark, _, trials = await _custom_board(session)
    await session.execute(
        sa.update(Trial).where(Trial.trial_id == trials[0][0]).values(owner_only=True)
    )
    await session.commit()

    refused = await _custom(client, benchmark, user=ADMIN)

    assert refused.status_code == 404, refused.text


async def test_a_partition_not_built_lists_no_other_partitions_trials(
    session, users
) -> None:
    """A pending partition's row is another board, so both lanes refuse as it does."""
    benchmark, _, _ = await _custom_board(session)
    dataset, group, _ = await _public_board(session)
    [stored] = await _boards(session, benchmark)
    board = await _board(session, dataset, group)
    await analyze_parts.mark_boards(
        session, [stored.board_id, board.board_id], analyze_parts.DEFINITION
    )
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    reader = Principal(user_id=READER, role=Role.CONTRIBUTOR)

    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable, match="being built"):
        await analyze_stats.read_group_new_trials(
            session, owner, benchmark, stored.group_id, "not-stored"
        )
    with pytest.raises(analyze_stats.AnalyzeStatsUnavailable, match="being built"):
        await analyze_stats.read_dataset_new_trials(
            session, reader, dataset, group, "not-stored"
        )


async def test_a_viewer_the_board_refuses_reads_no_new_trials(
    client, session, users
) -> None:
    """The read follows the board's own rule on both lanes."""
    benchmark, _, _ = await _custom_board(session)

    refused = await _custom(client, benchmark, user=STRANGER)

    assert refused.status_code == 404


async def test_a_private_dataset_group_is_its_creators_only(
    client, session, users
) -> None:
    """A custom dataset group has one reader, as its board read says."""
    dataset, members, _ = await _dataset(session)
    group = await _group(session, dataset, members, kind="custom", creator=ADMIN)
    await _round(session, members)
    await drain_score_queue(session)

    refused = await _public(client, dataset, group, user=READER)
    allowed = await _public(client, dataset, group, user=ADMIN)

    assert refused.status_code == 404
    assert allowed.status_code == 200, allowed.text
