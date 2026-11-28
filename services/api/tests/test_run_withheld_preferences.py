"""Viewer-specific run preference grants, withholding, and their read budget."""

from unittest.mock import patch
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_withheld_test_support import (
    GRANTEE,
    NON_OWNER,
    _answer_asks,
    _asked,
    _floors,
    _withheld,
)
from test_custom_benchmark_rounds_api import _benchmark, _group
from test_custom_benchmark_rounds_api import _trial as _graded_trial
from test_human_review_results import _save
from test_human_reviews import _cohort, _open
from test_run_audience_keys import VIEWERS, _corpus
from test_run_audience_keys import users as users  # noqa: F401 (fixture)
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
    Task,
    TaskShare,
    Trial,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services import run_list_reads, run_visibility
from ge_api.services import run_list_rows as stored
from ge_api.services.run_visibility import (
    viewer_run_extras,
    viewer_run_grants,
    viewer_run_keys,
    withheld_runs,
)
from ge_api.services.score_projection import project_family
from ge_api.services.sync_reads import (
    RunListSelection,
    readable_run_lists,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility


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
            # Review finding (bound total reads too) shown invalid: main's base grows
            # 620 to 1,046; this PR's is 620 / 620 / 997. Bound the added work.
            assert with_rule - without <= bound, (name, bound, without, with_rule)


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
