"""Stored rows a reader is not served while their run's ask waits: the live rule now
refuses a keyed run, or the row still holds a reward no longer everyone's."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmark_rounds_api import _benchmark, _group
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_human_review_results import _save
from test_human_reviews import _cohort, _open
from test_run_audience_keys import VIEWERS, _corpus
from test_run_list_rows import _reviewed_regrade

from ge_api.db.tables import (
    CustomBenchmarkTask,
    JobSubmission,
    RunGroupJob,
    RunGroupTask,
    RunListAsk,
    RunListFloor,
    RunListKey,
    RunListPart,
    RunListRow,
    ScoreRefreshQueue,
    Task,
    TaskShare,
    Trial,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services import run_list_reads, run_visibility, sync_reads
from ge_api.services import run_list_rows as stored
from ge_api.services.run_visibility import (
    job_visible_to,
    run_floors,
    viewer_run_extras,
    viewer_run_grants,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.score_projection import drain_queued, project_family
from ge_api.services.sync_reads import (
    RunListSelection,
    SyncAuthorizationRequest,
    authorize,
    readable_run_lists,
    zero_millis,
)
from ge_api.testing import worker_sessions
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility

NON_OWNER = VIEWERS["grant-less account"]
#: `_graded_trial` submits as the benchmark owner.
SUBMITTER = VIEWERS["benchmark owner"]
#: `_corpus` shares its benchmark with this reader.
GRANTEE = VIEWERS["benchmark grantee"]
OPERATOR = VIEWERS["operator"]


async def _answer_asks(session) -> None:
    """The consumer's pass after a worker commit: queued grades first, then each ask."""
    # That commit leaves its queued rows under its own xid, never the consumer's, so a
    # consumer commit projects none of them inline (`xact_id` 0, as other tests seed).
    await session.execute(
        sa.update(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.xact_id == sa.func.txid_current_if_assigned())
        .values(xact_id=0)
    )
    await drain_queued(worker_sessions(session))
    await stored.drain_run_asks(worker_sessions(session))


async def _public_run(
    session, *, owner_only: bool = False
) -> tuple[JobSubmission, Trial, Task]:
    """A graded run of a benchmark task with its row stored and its asks answered; with
    *owner_only* its trial is its submitter's alone, so the row holds no reward."""
    benchmark, tasks = await _benchmark(session, 1)
    task = tasks[0]
    task.visibility = TaskVisibility.BENCHMARK
    group = await _group(session, benchmark, tasks)
    job, trial = await _graded_trial(session, group, task)
    trial.owner_only = owner_only
    await session.flush()
    await _answer_asks(session)
    assert await _asked(session) == set()
    return job, trial, task


async def _asked(session) -> set[UUID]:
    """The runs with an outstanding ask."""
    return set(await session.scalars(sa.select(RunListAsk.job_id)))


async def _rewards(session, job_id: UUID) -> dict:
    """The trial rewards *job_id*'s stored row shows every reader."""
    row = await session.scalar(
        sa.select(RunListRow.row).where(RunListRow.job_id == job_id)
    )
    return row["trial_rewards"]


async def _withheld(
    session, principal, live: Sequence[UUID] | None = None
) -> set[UUID]:
    """The runs `withheld_runs` names for *principal*, its keys and *live*, by default
    the live shares `viewer_run_extras` names, as the authorize answer passes them."""
    keys = await viewer_run_keys(session, principal)
    if live is None:
        live = await viewer_run_extras(session, principal)
    return set(await session.scalars(withheld_runs(principal, keys, live)))


async def _live(session, principal, job_id: UUID) -> bool:
    """Whether the live rule lets *principal* read *job_id*."""
    found = await session.scalar(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.job_id == job_id, job_visible_to(principal)
        )
    )
    return found is not None


async def test_a_task_gone_private_withholds_its_run_from_a_non_owner_not_its_submitter(
    session, users
) -> None:
    """The run still holds the signed-in key, so a non-owner is withheld it until the
    pass; its submitter still reads it, and its row holds no reward to withhold."""
    job, _trial, task = await _public_run(session, owner_only=True)
    assert await _rewards(session, job.job_id) == {}
    assert await _withheld(session, NON_OWNER) == set()

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert job.job_id in await _asked(session)
    assert await _withheld(session, NON_OWNER) == {job.job_id}
    assert await _withheld(session, SUBMITTER) == set()


@pytest.mark.parametrize("narrowing", ["purged", "task private"])
async def test_a_visitor_is_withheld_a_run_it_no_longer_reads(
    session, users, narrowing
) -> None:
    """A purge or a task gone private leaves the run holding `audience:public` until
    the pass, and the visitor rule, purge included, refuses it."""
    job, _trial, task = await _public_run(session)
    held = set(
        await session.scalars(
            sa.select(RunListKey.key).where(RunListKey.job_id == job.job_id)
        )
    )
    assert "audience:public" in held

    if narrowing == "purged":
        job.purged_at = datetime.now(UTC)
    else:
        task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert job.job_id in await _asked(session)
    assert await _withheld(session, None) == {job.job_id}


async def _owner_only_after_store(session) -> tuple[JobSubmission, Trial]:
    """A stored public run whose trial then turns owner-only, its ask unanswered."""
    job, trial, _task = await _public_run(session)
    assert str(trial.trial_id) in await _rewards(session, job.job_id)
    trial.owner_only = True
    await session.flush()
    assert job.job_id in await _asked(session)
    return job, trial


async def test_a_trial_turned_owner_only_withholds_the_row_from_non_owner_and_submitter(
    session, users
) -> None:
    """Both still read the run, but its row shows the trial's reward to every reader,
    so both are withheld it while the ask waits."""
    job, _trial = await _owner_only_after_store(session)

    for principal in (NON_OWNER, SUBMITTER, OPERATOR):
        assert await _live(session, principal, job.job_id)
        assert await _withheld(session, principal) == {job.job_id}


async def test_a_trial_turned_owner_only_withholds_a_share_part_holding_its_reward(
    session, users
) -> None:
    """A private benchmark run's reward sits in its share part, not its row; turned
    owner-only, the grantee still reaches the run by its share, so it is withheld."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=GRANTEE.user_id,
            granted_by=SUBMITTER.user_id,
        )
    )
    group = await _group(session, benchmark, tasks)
    job, trial = await _graded_trial(session, group, tasks[0])
    await session.flush()
    await _answer_asks(session)
    shared = await session.scalar(
        sa.select(RunListPart.body).where(
            RunListPart.job_id == job.job_id,
            RunListPart.key == f"bench:{benchmark.benchmark_id}",
        )
    )
    assert await _rewards(session, job.job_id) == {}
    assert str(trial.trial_id) in shared["trial_rewards"]
    assert await _withheld(session, GRANTEE) == set()

    trial.owner_only = True
    await session.flush()

    assert job.job_id in await _asked(session)
    assert await _live(session, GRANTEE, job.job_id)
    assert await _withheld(session, GRANTEE) == {job.job_id}


async def test_the_consumers_pass_ends_the_withholding(session, users) -> None:
    """The pass rewrites the row without the owner-only reward and deletes the ask, so
    no reader is withheld the run any longer."""
    job, trial = await _owner_only_after_store(session)

    await _answer_asks(session)

    assert await _asked(session) == set()
    assert str(trial.trial_id) not in await _rewards(session, job.job_id)
    for principal in (NON_OWNER, SUBMITTER):
        assert await _withheld(session, principal) == set()


async def test_a_purged_run_withholds_its_rewarded_row_from_a_signed_in_reader(
    session, users
) -> None:
    """A signed-in reader still reads a purged run, but its row shows a reward only
    an unpurged run's trial gives every reader, so it is withheld until the pass."""
    job, trial, _task = await _public_run(session)
    assert str(trial.trial_id) in await _rewards(session, job.job_id)

    job.purged_at = datetime.now(UTC)
    await session.flush()

    assert job.job_id in await _asked(session)
    assert await _live(session, NON_OWNER, job.job_id)
    assert await _withheld(session, NON_OWNER) == {job.job_id}


async def test_an_owner_only_reward_already_out_of_the_row_withholds_nothing(
    session, users
) -> None:
    """An unrelated ask on a run whose owner-only trial the row already leaves out
    withholds it from no reader: the trial alone is not the row showing its reward."""
    job, _trial, task = await _public_run(session, owner_only=True)
    assert await _rewards(session, job.job_id) == {}

    task.title = "Renamed"
    await session.flush()

    assert job.job_id in await _asked(session)
    for name, principal in VIEWERS.items():
        assert await _withheld(session, principal) == set(), name


async def test_an_ask_on_an_untouched_public_run_withholds_nothing(
    session, users
) -> None:
    """A run every reader still reads, whose row shows only rewards everyone reads, is
    withheld from no reader while an ask for it waits."""
    job, trial, task = await _public_run(session)
    assert str(trial.trial_id) in await _rewards(session, job.job_id)

    task.title = "Renamed"
    await session.flush()

    assert job.job_id in await _asked(session)
    for name, principal in VIEWERS.items():
        assert await _withheld(session, principal) == set(), name


async def _runs_of_a_new_task(session, count: int) -> Task:
    """*count* graded runs of one new benchmark task, one trial each; the asks they
    leave are not answered."""
    benchmark, tasks = await _benchmark(session, 1)
    tasks[0].visibility = TaskVisibility.BENCHMARK
    group = await _group(session, benchmark, tasks)
    for _ in range(count):
        await _graded_trial(session, group, tasks[0])
    return tasks[0]


async def _store_runs_without_asks(
    session, asked: Task, count: int, title: str
) -> None:
    """Store the rows of *count* new runs, then rename the task *asked* so only its
    runs have asks."""
    await _runs_of_a_new_task(session, count)
    await _answer_asks(session)
    asked.title = title
    await session.flush()


async def _asked_preference_trial_bound(session) -> int:
    """Count each asked preference part's own regrade, source and lineage trials."""
    return await session.scalar(
        sa.text(
            """WITH RECURSIVE parts AS (
                SELECT part.job_id AS part_job, part.part, part.key
                FROM run_list_parts part
                WHERE part.has_preference AND EXISTS (
                    SELECT 1 FROM run_list_asks ask WHERE ask.job_id = part.job_id
                )
            ), lineage(part_job, part, key, job_id) AS (
                SELECT part_job, part, key, part_job FROM parts
                UNION
                SELECT lineage.part_job, lineage.part, lineage.key, parent.job_id
                FROM lineage JOIN job_submissions job ON job.job_id = lineage.job_id
                LEFT JOIN trials source ON source.trial_id = job.retry_of_trial_id
                LEFT JOIN trials regrade ON regrade.job_id = job.job_id
                LEFT JOIN trial_grades grade ON grade.grade_trial_id = regrade.trial_id
                    AND grade.run_trial_id != grade.grade_trial_id
                LEFT JOIN trials graded ON graded.trial_id = grade.run_trial_id
                JOIN job_submissions parent ON parent.job_id IN (
                    job.retry_of_job_id, job.source_agent_job_id,
                    source.job_id, graded.job_id
                )
            )
            SELECT count(*) FROM lineage JOIN trials
              ON trials.job_id = lineage.job_id"""
        )
    )


async def _withheld_trial_reads(
    session, source: UUID, regrade: UUID, *, analyze_grades: bool
) -> dict[str, tuple[int, int]]:
    """Each viewer's trial reads without and with the stale-preference rule."""
    await session.execute(
        sa.text(
            "ANALYZE trials, trial_rewards, job_submissions, jobs, run_list_asks, "
            "run_list_rows, run_list_keys, run_list_parts"
        )
    )
    if analyze_grades:
        await session.execute(sa.text("ANALYZE trial_grades"))
    counted = sa.text(
        "SELECT coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0) "
        "FROM pg_stat_xact_user_tables WHERE relname = 'trials'"
    )
    reads = {}
    for name, principal in VIEWERS.items():
        keys = await viewer_run_keys(session, principal)
        live, preference_keys = await viewer_run_grants(session, principal)
        if name == "benchmark grantee":
            key = f"live:{source}"
            assert key in preference_keys and key not in keys and source not in live
            assert (
                await session.scalar(
                    sa.select(RunListPart.job_id).where(
                        RunListPart.job_id == regrade,
                        RunListPart.key == key,
                        RunListPart.has_preference,
                    )
                )
                == regrade
            )
            assert (
                regrade in live
                or await session.scalar(
                    sa.select(RunListKey.job_id).where(
                        RunListKey.job_id == regrade, RunListKey.key.in_(keys)
                    )
                )
                == regrade
            )
        with patch.object(run_visibility, "stale_preference", return_value=sa.false()):
            before = await session.scalar(counted)
            assert (
                set(
                    await session.scalars(
                        withheld_runs(principal, keys, live, preference_keys)
                    )
                )
                == set()
            )
            without = await session.scalar(counted) - before
        before = await session.scalar(counted)
        assert (
            set(
                await session.scalars(
                    withheld_runs(principal, keys, live, preference_keys)
                )
            )
            == set()
        )
        reads[name] = without, await session.scalar(counted) - before
    return reads


@pytest.mark.parametrize(
    "analyze_grades", [False, True], ids=["stale-grades", "analyzed-grades"]
)
async def test_the_withheld_rule_reads_the_asked_runs_trials_not_every_trial(
    session, users, analyze_grades
) -> None:
    """K_asked is 20: four asked preference parts each reach five trials; every
    viewer's extra reads stay within that bound as unrelated trials grow."""
    source, _source_trial, regrade = await _shared_regrade_without_source_row(session)
    task = await _runs_of_a_new_task(session, 150)
    await _answer_asks(session)
    task.title = "Renamed"
    await session.flush()
    assert len(await _asked(session)) == 150

    await _store_runs_without_asks(session, task, 100, "Renamed twice")
    session.add(RunListAsk(job_id=regrade.job_id))
    await session.flush()
    few_bound = await _asked_preference_trial_bound(session)
    few = await _withheld_trial_reads(
        session, source.job_id, regrade.job_id, analyze_grades=analyze_grades
    )
    await _store_runs_without_asks(session, task, 600, "Renamed thrice")
    session.add(RunListAsk(job_id=regrade.job_id))
    await session.flush()
    many_bound = await _asked_preference_trial_bound(session)
    many = await _withheld_trial_reads(
        session, source.job_id, regrade.job_id, analyze_grades=analyze_grades
    )

    await _store_runs_without_asks(session, task, 1800, "Renamed four times")
    session.add(RunListAsk(job_id=regrade.job_id))
    await session.flush()
    third_bound = await _asked_preference_trial_bound(session)
    third = await _withheld_trial_reads(
        session, source.job_id, regrade.job_id, analyze_grades=analyze_grades
    )

    assert len(await _asked(session)) == 151
    assert all(
        few[name][0] > 0 for name in ("visitor", "benchmark grantee", "benchmark owner")
    )
    assert few_bound == many_bound == third_bound == 20
    for bound, measurements in (
        (few_bound, few),
        (many_bound, many),
        (third_bound, third),
    ):
        for name in ("visitor", "benchmark grantee", "benchmark owner"):
            without, with_rule = measurements[name]
            assert with_rule - without <= bound, (name, bound, without, with_rule)


async def test_with_no_asks_nothing_is_withheld(session, users) -> None:
    """Once the pass answers every ask after narrowing writes, the statement names no
    run for any reader."""
    owner_only, trial, _task = await _public_run(session)
    purged, _trial, private = await _public_run(session)
    trial.owner_only = True
    purged.purged_at = datetime.now(UTC)
    private.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert {owner_only.job_id, purged.job_id} <= await _asked(session)

    await _answer_asks(session)

    assert await _asked(session) == set()
    for name, principal in VIEWERS.items():
        assert await _withheld(session, principal) == set(), name


async def test_a_run_whose_row_no_key_of_the_reader_opens_is_not_named_to_it(
    session, users
) -> None:
    """A legacy run with no task holds no audience key, yet its row shows a public
    trial's reward; while an ask waits only its keyed readers are told it is held."""
    job, trial, _task = await _public_run(session)
    job.task_id = None
    await session.flush()
    await _answer_asks(session)
    held = set(
        await session.scalars(
            sa.select(RunListKey.key).where(RunListKey.job_id == job.job_id)
        )
    )
    assert not held & set(await viewer_run_keys(session, NON_OWNER))
    assert str(trial.trial_id) in await _rewards(session, job.job_id)

    trial.owner_only = True
    await session.flush()

    assert job.job_id in await _asked(session)
    assert not await _live(session, NON_OWNER, job.job_id)
    assert job.job_id not in await _withheld(session, NON_OWNER)
    assert job.job_id in await _withheld(session, SUBMITTER)
    # A reader the run reaches only as a live share is still withheld its row.
    assert job.job_id in await _withheld(session, NON_OWNER, [job.job_id])


async def test_a_regrade_whose_source_turned_owner_only_is_withheld_with_its_preference(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """The regrade's row holds the preference its public source gave it, so once that
    trial is owner-only only its owner is served it, until the pass floors it."""
    job_ids = await _reviewed_regrade(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    regrade, source_trial, task_id = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.retry_of_trial_id,
                JobSubmission.task_id,
            ).where(
                JobSubmission.job_id.in_(job_ids),
                JobSubmission.retry_of_trial_id.is_not(None),
            )
        )
    ).one()
    task = await session.get(Task, task_id)
    task.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    await _answer_asks(session)
    row = await session.scalar(
        sa.select(RunListRow.row).where(RunListRow.job_id == regrade)
    )
    assert row["human_preference"] is not None
    assert await _withheld(session, NON_OWNER) == set()

    trial = await session.get(Trial, source_trial)
    trial.owner_only = True
    await session.flush()

    assert regrade in await _asked(session)
    assert regrade in await _withheld(session, NON_OWNER)
    await _answer_asks(session)
    assert await _withheld(session, NON_OWNER) == set()
    redirects = await session.scalars(
        sa.select(RunListPart.key).where(
            RunListPart.job_id == regrade,
            RunListPart.body.has_key("human_preference"),
        )
    )
    assert list(redirects), "the source's preference moved out of the row into parts"
    assert str(regrade) in await _floors(session, NON_OWNER)


async def test_a_regrade_with_a_shared_preference_is_withheld_when_its_source_closes(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """A stale shared part must not outlive the reader's source-trial access."""
    job_ids = await _reviewed_regrade(
        client, session, users, monkeypatch, bundle_storage, api_app
    )
    regrade, source_id = (
        await session.execute(
            sa.select(JobSubmission.job_id, JobSubmission.retry_of_trial_id).where(
                JobSubmission.job_id.in_(job_ids),
                JobSubmission.retry_of_trial_id.is_not(None),
            )
        )
    ).one()
    await _answer_asks(session)
    reader = VIEWERS["published-benchmark reader"]
    row = await session.get(RunListRow, regrade)
    assert row.row["human_preference"] is None
    held = set(await viewer_run_keys(session, reader))
    parts = list(
        await session.scalars(
            sa.select(RunListPart).where(RunListPart.job_id == regrade)
        )
    )
    assert any(p.key in held and "human_preference" in p.body for p in parts)
    assert regrade not in await _withheld(session, reader)
    source = await session.get(Trial, source_id)
    source.owner_only = True
    await session.flush()
    assert regrade in await _asked(session)
    assert regrade in await _withheld(session, reader)
    await _answer_asks(session)
    assert regrade not in await _withheld(session, reader)
    assert str(regrade) in await _floors(session, reader)


async def test_a_runs_selection_answers_each_withheld_run_as_its_own_kind(
    session, users
) -> None:
    """The authorize answer for a runs selection carries `run_withheld` ids, so Zero's
    context lists them; a reader with none withheld gets none of that kind."""
    job, _trial, task = await _public_run(session, owner_only=True)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    for principal, expected in ((NON_OWNER, [job.job_id]), (SUBMITTER, [])):
        _keys, resources = await readable_run_lists(
            session, principal, [RunListSelection()]
        )
        assert [r.id for r in resources if r.kind == "run_withheld"] == expected


async def test_a_live_share_whose_row_shows_a_hidden_reward_is_withheld_from_its_reader(
    session, users
) -> None:
    """The grantee reads a share across a changed task live, but the row it is served
    still shows a reward since made owner-only, so that reader is withheld it too."""
    jobs, _benchmark, successor = await _corpus(session)
    successor.visibility = TaskVisibility.LISTED
    successor.state = ReviewState.ACCEPTED
    await session.flush()
    await _answer_asks(session)
    shared = jobs["changed version"]
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == shared.job_id))
    assert shared.job_id in await viewer_run_extras(session, GRANTEE)
    assert str(trial.trial_id) in await _rewards(session, shared.job_id)

    trial.owner_only = True
    await session.flush()

    assert shared.job_id in await _asked(session)
    assert shared.job_id in await _withheld(session, GRANTEE)
    _keys, resources = await readable_run_lists(session, GRANTEE, [RunListSelection()])
    assert shared.job_id in {r.id for r in resources if r.kind == "run_withheld"}


async def test_a_preference_live_key_does_not_require_the_sources_list_row(
    session, users
) -> None:
    """A shared source can authorize a regrade's part before its own row exists."""
    jobs, benchmark, successor = await _corpus(session)
    successor.visibility = TaskVisibility.LISTED
    successor.state = ReviewState.ACCEPTED
    await session.flush()
    await _answer_asks(session)
    source = jobs["changed version"]
    regrade = jobs["launched"]
    key = f"live:{source.job_id}"
    assert source.job_id in await viewer_run_extras(session, GRANTEE)
    session.add(
        RunListPart(
            job_id=regrade.job_id,
            part="share_part",
            key=key,
            body={
                "human_preference": {
                    "machine_result_role": "execution_integrity",
                    "review_enabled": True,
                    "preferred_count": 1,
                    "decided_count": 1,
                    "leading": True,
                }
            },
        )
    )
    await session.execute(
        sa.delete(RunListRow).where(RunListRow.job_id == source.job_id)
    )
    await session.flush()
    assert source.job_id not in await viewer_run_extras(session, GRANTEE)
    keys, resources = await readable_run_lists(session, GRANTEE, [RunListSelection()])
    assert key not in keys
    assert any(
        r.kind == "run_preference_source" and r.id == source.job_id for r in resources
    )
    viewer = await run_list_reads._viewer(session, GRANTEE)
    selected = (
        sa.select(RunListRow.job_id)
        .where(RunListRow.job_id == regrade.job_id)
        .subquery()
    )
    bodies = await session.scalar(
        sa.select(run_list_reads._unlocked(selected, viewer)).select_from(selected)
    )
    assert any(
        body.get("human_preference", {}).get("preferred_count") == 1
        for body in bodies or []
    )
    await session.execute(
        sa.delete(CustomBenchmarkShare).where(
            CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkShare.user_id == GRANTEE.user_id,
        )
    )
    keys, resources = await readable_run_lists(session, GRANTEE, [RunListSelection()])
    assert key not in keys
    assert not any(
        r.kind == "run_preference_source" and r.id == source.job_id for r in resources
    )


async def _shared_regrade_without_source_row(session):
    """A real shared regrade with its preference stored but its source row missing."""
    jobs, _source_benchmark, successor = await _corpus(
        session, include_unapproved_skill2env_cases=False
    )
    successor.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=successor.task_id,
            user_id=GRANTEE.user_id,
            granted_by="dev-contributor",
            can_edit=False,
        )
    )
    benchmark, _tasks = await _benchmark(session, 1)
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=1,
            task_id=successor.task_id,
            task_digest=successor.digest,
        )
    )
    await session.flush()
    group = await _group(session, benchmark, [successor])
    await session.execute(
        sa.update(RunGroupTask)
        .where(RunGroupTask.group_id == group.group_id)
        .values(machine_result_role="execution_integrity")
    )
    source = jobs["changed version"]
    source_trial = await session.scalar(
        sa.select(Trial).where(Trial.job_id == source.job_id)
    )
    session.add(
        RunGroupJob(
            group_id=group.group_id, task_id=successor.task_id, job_id=source.job_id
        )
    )
    regrade, _trial = await _graded_trial(session, group, successor, member=False)
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == regrade.job_id)
        .values(
            retry_of_trial_id=source_trial.trial_id,
            source_agent_job_id=source.job_id,
            grading_purpose=REPLACE_GRADING,
        )
    )
    await session.flush()
    await project_family(session, successor.org, successor.name)
    await _answer_asks(session)
    await stored.store_runs(session, [source.job_id, regrade.job_id])
    await session.flush()
    await session.execute(
        sa.delete(RunListRow).where(RunListRow.job_id == source.job_id)
    )
    await session.flush()
    return source, source_trial, regrade


async def test_a_preference_only_grant_unlocks_only_the_written_preference(
    session, users
) -> None:
    """A source-only grant on a real regrade exposes no rewards or other fields."""
    source, _, regrade = await _shared_regrade_without_source_row(session)
    keys = await viewer_run_keys(session, GRANTEE)
    live, preferences = await viewer_run_grants(session, GRANTEE)
    key = f"live:{source.job_id}"
    assert key in preferences and key not in keys and source.job_id not in live
    only_preference = run_list_reads.Viewer(GRANTEE, [], [], [key])
    selected = (
        sa.select(RunListRow.job_id)
        .where(RunListRow.job_id == regrade.job_id)
        .subquery()
    )
    bodies = await session.scalar(
        sa.select(run_list_reads._unlocked(selected, only_preference))
    )
    assert bodies and all(set(body) == {"human_preference"} for body in bodies)


async def test_stale_live_preference_is_withheld_without_a_source_row(
    session, users
) -> None:
    """A live preference grant withholds a regrade when its source trial closes."""
    source, source_trial, regrade = await _shared_regrade_without_source_row(session)
    key = f"live:{source.job_id}"
    assert (
        await session.scalar(
            sa.select(RunListPart.job_id).where(
                RunListPart.job_id == regrade.job_id,
                RunListPart.key == key,
                RunListPart.has_preference,
            )
        )
        == regrade.job_id
    )
    assert source.job_id not in await viewer_run_extras(session, GRANTEE)
    keys = await viewer_run_keys(session, GRANTEE)
    live, preference_keys = await viewer_run_grants(session, GRANTEE)
    assert key in preference_keys and key not in keys
    assert regrade.job_id not in set(
        await session.scalars(withheld_runs(GRANTEE, keys, live, preference_keys))
    )

    assert regrade.job_id not in await _asked(session)
    source_trial.owner_only = True
    await session.flush()
    assert regrade.job_id in await _asked(session)
    live, preference_keys = await viewer_run_grants(session, GRANTEE)
    assert key in preference_keys and source.job_id not in live
    assert regrade.job_id in set(
        await session.scalars(withheld_runs(GRANTEE, keys, live, preference_keys))
    )
    _keys, resources = await readable_run_lists(session, GRANTEE, [RunListSelection()])
    assert regrade.job_id in {r.id for r in resources if r.kind == "run_withheld"}


async def test_a_share_the_live_rule_still_honours_withholds_nothing_while_asks_wait(
    session, users
) -> None:
    """An unrelated ask on runs the grantee reads through its benchmark key withholds
    none: the live rule still lets it read them, and their rows hide nothing new."""
    jobs, benchmark, _successor = await _corpus(session)
    await _answer_asks(session)
    key = f"bench:{benchmark.benchmark_id}"
    assert key in await viewer_run_keys(session, GRANTEE)
    keyed = set(
        await session.scalars(sa.select(RunListKey.job_id).where(RunListKey.key == key))
    )
    task = await session.get(Task, jobs["launched"].task_id)

    task.title = "Renamed"
    await session.flush()

    waiting = keyed & await _asked(session)
    assert waiting
    for job_id in waiting:
        assert await _live(session, GRANTEE, job_id)
    assert await _withheld(session, GRANTEE) == set()


async def test_a_runs_selection_names_no_withheld_run_the_caller_cannot_reach(
    session, users
) -> None:
    """A legacy run with no task holds no key a stranger has, though its row shows a
    public trial's reward: the authorize answer must not disclose its id to them."""
    job, trial, _task = await _public_run(session)
    job.task_id = None
    await session.flush()
    await _answer_asks(session)
    trial.owner_only = True
    await session.flush()
    assert job.job_id in await _asked(session)

    for principal, expected in ((NON_OWNER, set()), (SUBMITTER, {job.job_id})):
        _keys, resources = await readable_run_lists(
            session, principal, [RunListSelection()]
        )
        assert {r.id for r in resources if r.kind == "run_withheld"} == expected


async def _answer_ids(session, principal) -> set[str]:
    """Every id the `/sync/authorize` answer for a runs ask carries for *principal*, in
    `allowed`, whatever its kind."""
    if await session.get(User, principal.user_id) is None:
        session.add(User(user_id=principal.user_id, role=principal.role))
        await session.flush()
    answer = await authorize(
        session,
        principal.user_id,
        SyncAuthorizationRequest(run_lists=[RunListSelection()]),
    )
    assert answer is not None
    return {resource["id"] for resource in answer["allowed"]}


async def test_the_answer_never_names_a_run_to_a_stranger_who_holds_no_key_of_it(
    session, users
) -> None:
    """A taskless run no key or share opens for a stranger, its row showing a since
    owner-only reward, is in none of the stranger's ids and in its submitter's."""
    job, trial, _task = await _public_run(session)
    job.task_id = None
    await session.flush()
    await _answer_asks(session)
    trial.owner_only = True
    await session.flush()
    assert job.job_id in await _asked(session)
    assert not await _live(session, NON_OWNER, job.job_id)

    assert str(job.job_id) not in await _answer_ids(session, NON_OWNER)
    assert str(job.job_id) in await _answer_ids(session, SUBMITTER)


async def test_the_answer_names_a_withheld_run_only_to_a_reader_who_read_it_before(
    session, users
) -> None:
    """The one stranger told a run is withheld holds a key of its stored row, so the
    live rule let it read the run at the last pass: the id is one it already had."""
    job, _trial, task = await _public_run(session)
    assert await _live(session, NON_OWNER, job.job_id)
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    assert str(job.job_id) in await _answer_ids(session, NON_OWNER)
    assert not await _live(session, NON_OWNER, job.job_id)


async def _floors(session, principal) -> dict[str, int]:
    """The release floors (`run_floors`) the authorize answer for a runs ask gives
    *principal*: each run's id and the epoch milliseconds its replica row must reach."""
    if await session.get(User, principal.user_id) is None:
        session.add(User(user_id=principal.user_id, role=principal.role))
        await session.flush()
    answer = await authorize(
        session,
        principal.user_id,
        SyncAuthorizationRequest(run_lists=[RunListSelection()]),
    )
    assert answer is not None
    return {floor["id"]: floor["at"] for floor in answer["run_floors"]}


async def _computed_ms(session, job_id: UUID) -> float:
    """The epoch milliseconds of *job_id*'s stored row, as Zero's replica carries it."""
    computed = await session.scalar(
        sa.select(RunListRow.computed_at).where(RunListRow.job_id == job_id)
    )
    return _zero_ms(computed)


@pytest.mark.parametrize("narrowing", ["owner only", "purged", "task private"])
async def test_a_pass_that_narrows_a_run_leaves_its_old_readers_a_floor(
    session, users, narrowing
) -> None:
    """Once the pass deletes the ask, a reader holding a key of the old row still gets
    a floor its rewritten row meets, so a replica trailing the pass cannot serve it."""
    job, trial, task = await _public_run(session)
    if narrowing == "owner only":
        trial.owner_only = True
    elif narrowing == "purged":
        job.purged_at = datetime.now(UTC)
    else:
        task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    await _answer_asks(session)

    assert await _asked(session) == set()
    assert await _withheld(session, NON_OWNER) == set()
    floor = (await _floors(session, NON_OWNER))[str(job.job_id)]
    assert floor <= await _computed_ms(session, job.job_id)


async def test_a_revocation_landing_mid_pass_still_floors_the_row_it_narrowed(
    session, users, monkeypatch
) -> None:
    """A trial turned owner-only after the pass's first reads is stored narrowed, so
    the floor follows the rows the pass wrote, not what the sources were before it."""
    job, trial, task = await _public_run(session)
    task.title = "Renamed"
    await session.flush()
    store = stored.store_runs

    async def revoke_then_store(worker, job_ids, at=None) -> int:
        """Turn the trial owner-only between the pass's first reads and its write."""
        await worker.execute(
            sa.update(Trial)
            .where(Trial.trial_id == trial.trial_id)
            .values(owner_only=True)
        )
        return await store(worker, job_ids, at)

    monkeypatch.setattr(stored, "store_runs", revoke_then_store)
    await _answer_asks(session)

    floor = (await _floors(session, NON_OWNER))[str(job.job_id)]
    assert floor <= await _computed_ms(session, job.job_id)


async def _floor_at(session, job_id: UUID) -> datetime:
    """The latest floor stored for *job_id*, under any key."""
    return await session.scalar(
        sa.select(sa.func.max(RunListFloor.floor_at)).where(
            RunListFloor.job_id == job_id
        )
    )


async def test_a_run_narrowed_again_gets_a_floor_past_the_row_it_reopened_with(
    session, users
) -> None:
    """Narrow, widen, narrow again: the second floor passes the widened row's time, so
    a replica still holding that row cannot serve it, and the last row meets it."""
    job, trial, _task = await _public_run(session)
    trial.owner_only = True
    await session.flush()
    await _answer_asks(session)
    trial.owner_only = False
    await session.flush()
    await _answer_asks(session)
    widened = await session.scalar(
        sa.select(RunListRow.computed_at).where(RunListRow.job_id == job.job_id)
    )
    trial.owner_only = True
    await session.flush()

    await _answer_asks(session)

    floor = await _floor_at(session, job.job_id)
    assert floor > widened
    assert floor <= await session.scalar(
        sa.select(RunListRow.computed_at).where(RunListRow.job_id == job.job_id)
    )


async def test_a_run_that_only_loses_a_key_floors_its_old_key_holders(
    session, users
) -> None:
    """An owner-only run's row holds no reward everyone reads; making its task private
    still drops `audience:public`, so a reader who held it is given a floor."""
    job, _trial, task = await _public_run(session, owner_only=True)
    await _answer_asks(session)
    await session.execute(sa.delete(RunListFloor))
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    await _answer_asks(session)

    assert str(job.job_id) in await _floors(session, NON_OWNER)


def _zero_ms(at: datetime) -> float:
    """*at* as zero-cache's `timestampToFpMillis` carries it: whole milliseconds plus
    the leftover microseconds, so the replica's `computedAt` keeps sub-ms time."""
    micros = (at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    return float(micros // 1000) + float(micros % 1000 * 1000) * 1e-6


def _zero_binary_ms(at: datetime) -> float:
    """*at* as zero-cache's binary-COPY `decodeTimestamp` carries it on initial sync:
    microseconds since 2000-01-01 divided by 1e3, plus that epoch in milliseconds."""
    micros = (at - datetime(2000, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    return float(micros) / 1e3 + 946_684_800_000.0


def test_a_floor_is_met_by_either_zero_decoding_and_by_no_earlier_microsecond() -> None:
    """A replica row may arrive by text replication or binary initial copy, which can
    round an instant an ulp apart; its floor admits both and neither of the prior µs."""
    start = datetime(2026, 11, 16, 4, 53, tzinfo=UTC)
    for step in range(20_000):
        at = start + timedelta(microseconds=step)
        floor, earlier = zero_millis(at), at - timedelta(microseconds=1)
        assert floor <= _zero_ms(at), at
        assert floor <= _zero_binary_ms(at), at
        assert floor > max(_zero_ms(earlier), _zero_binary_ms(earlier)), at


async def test_a_floor_admits_its_own_row_and_no_row_from_earlier_in_its_millisecond(
    session, users
) -> None:
    """The floor meets the rewritten row's `computedAt` to the microsecond, so a
    replica row written a microsecond earlier, inside the same millisecond, fails it."""
    job, trial, _task = await _public_run(session)
    trial.owner_only = True
    await session.flush()

    await _answer_asks(session)

    computed = await session.scalar(
        sa.select(RunListRow.computed_at).where(RunListRow.job_id == job.job_id)
    )
    floor = (await _floors(session, NON_OWNER))[str(job.job_id)]
    assert floor <= min(_zero_ms(computed), _zero_binary_ms(computed))
    assert floor > _zero_ms(computed - timedelta(microseconds=1))


async def test_a_new_review_vote_changes_preferences_and_floors_no_run(
    client, session, users, monkeypatch, bundle_storage, api_app
) -> None:
    """A saved decision moves its runs' vote counts but hides nothing, so its pass
    writes no floor and no viewer's runs query grows a term for it."""
    _benchmark, group_id, task_id, _rows = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    await _answer_asks(session)
    preferences = sa.select(RunListRow.job_id, RunListRow.row["human_preference"])
    before = dict((await session.execute(preferences)).all())
    path, opened = await _open(client, group_id, task_id)

    await _save(
        client, path, opened, "favorite", [opened["candidates"][0]["candidate_id"]]
    )
    await _answer_asks(session)

    assert dict((await session.execute(preferences)).all()) != before
    assert not (await session.execute(sa.select(RunListFloor))).all()


async def test_a_reader_reaching_a_run_only_by_live_share_is_given_its_floor(
    session, users
) -> None:
    """A reader holding no key at all, only the run as a live share, is answered the
    narrowed run's floor by its id; with neither, no floor."""
    job, trial, _task = await _public_run(session)
    trial.owner_only = True
    await session.flush()

    await _answer_asks(session)

    floored = dict((await session.execute(run_floors([], [job.job_id]))).all())
    assert floored[job.job_id] == await session.scalar(
        sa.select(RunListRow.computed_at).where(RunListRow.job_id == job.job_id)
    )
    assert not (await session.execute(run_floors([], []))).all()


async def test_the_authorize_answer_floors_a_run_its_reader_reaches_by_live_share(
    session, users, monkeypatch
) -> None:
    """`authorize` passes the reader's live-share ids to `run_floors`: dropping the task
    floors `signed_in` readers, the later owner-only pass only the share's reader."""
    job, trial, _task = await _public_run(session)
    job.task_id = None
    await session.flush()
    await _answer_asks(session)
    keyed = (await _floors(session, NON_OWNER))[str(job.job_id)]
    trial.owner_only = True
    await session.flush()
    await _answer_asks(session)
    latest = zero_millis(await _floor_at(session, job.job_id))
    assert latest > keyed
    assert (await _floors(session, NON_OWNER))[str(job.job_id)] == keyed

    async def shared(_session, principal):
        """The run as *principal*'s one live share, as `live_shared_runs` lends it."""
        return ([job.job_id] if principal.user_id == NON_OWNER.user_id else []), []

    monkeypatch.setattr(sync_reads, "viewer_run_grants", shared)

    assert (await _floors(session, NON_OWNER))[str(job.job_id)] == latest


async def test_a_pass_that_narrows_nothing_leaves_no_floor(session, users) -> None:
    """A rename moves the run's family key, which only filters, and narrows nothing,
    so no signed-in reader is given a floor for it (a visitor asks no answer)."""
    job, _trial, task = await _public_run(session)
    task.title = "Renamed"
    await session.flush()

    await _answer_asks(session)

    for name, principal in VIEWERS.items():
        if principal is not None:
            assert str(job.job_id) not in await _floors(session, principal), name


async def test_a_floor_reaches_no_reader_who_held_no_key_of_the_old_row(
    session, users
) -> None:
    """A taskless run's old row holds no audience key, so a stranger is never told of
    its floor, while its submitter, who held its key, is."""
    job, trial, _task = await _public_run(session)
    job.task_id = None
    await session.flush()
    await _answer_asks(session)
    # Going taskless dropped `audience:public` and floored it; ask only the next pass.
    await session.execute(sa.delete(RunListFloor))
    trial.owner_only = True
    await session.flush()

    await _answer_asks(session)

    assert str(job.job_id) not in await _floors(session, NON_OWNER)
    assert str(job.job_id) in await _floors(session, SUBMITTER)
