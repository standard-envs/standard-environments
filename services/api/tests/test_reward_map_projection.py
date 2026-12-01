"""A task's score and solved flag come from its dataset's reward map row: DeepSWE's
f2p fraction is the grade, `reward` stays resolved, and a sentinel after agent work
is a 0."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _trial
from dataset_reads_api_support import _digest, _publication
from harbor_dataset_test_support import session_scope_for
from run_totals_support import _page, _project, _public_family
from sqlalchemy.exc import IntegrityError
from test_score_projection_check import _run as _check

from ge_api.db.tables import (
    CanonicalDatasetTask,
    JobOutcome,
    ScoreRefreshQueue,
    Task,
    TrialOutcome,
    TrialReward,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.reward_map_rescore import mapped_families, rescore_report
from ge_api.services.reward_rules import reward_rows
from ge_api.services.runs import trial_reward_summaries
from ge_api.services.task_deletion import remove_version
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import Principal, Role
from ge_core.reward_map import DEFAULT_ROW, REWARD_MAP_BY_DATASET

#: Dimensions the shared DeepSWE grader writes (tests/grader.py:270-279, :328).
DEEP_SWE = {
    "f2p_total": 60.0,
    "f2p_passed": 59.0,
    "p2p_total": 10.0,
    "p2p_passed": 10.0,
    "f2p": 59 / 60,
    "p2p": 1.0,
    "partial": 59 / 60,
}


async def _enroll(session, task, dataset):
    """Publish *dataset* with *task* as its one member; returns the publication id."""
    publication = await _publication(session, name=dataset, seed=dataset, task_count=1)
    session.add(
        CanonicalDatasetTask(
            dataset_id=publication,
            ordinal=0,
            source_task_id="upstream-0",
            harbor_name=f"{task.org}/{task.name}",
            bundle_path="tasks/0",
            task_id=task.task_id,
            task_digest=task.digest,
            bundle_manifest_digest=_digest(dataset + "b"),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=0,
            dimensions=["correctness"],
            app_identities=[],
        )
    )
    await session.flush()
    return publication


async def _dimensions(session, trial, dimensions):
    """Record *dimensions* beside the trial's `reward`, as the shared grader does."""
    for name, value in dimensions.items():
        session.add(
            TrialReward(
                trial_id=trial.trial_id, dimension=name, value=value, status="scored"
            )
        )
    await session.flush()


async def _outcome(session, trial):
    """The trial's stored outcome."""
    return await session.scalar(
        sa.select(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .execution_options(populate_existing=True)
    )


async def test_deep_swe_grade_is_the_f2p_fraction_and_reward_marks_solved(
    client, session, users
):
    """59 of 60 f2p tests grade 0.98 and are not solved; a resolved run grades 1."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    base = datetime(2026, 10, 1, tzinfo=UTC)
    _, almost = await _trial(session, group, task, reward=0.0, finished_at=base)
    _, solved = await _trial(
        session, group, task, reward=1.0, finished_at=base + timedelta(minutes=1)
    )
    await _dimensions(session, almost, DEEP_SWE)
    await _dimensions(session, solved, {**DEEP_SWE, "f2p": 1.0, "partial": 1.0})
    await _project(session, task)

    first, second = await _outcome(session, almost), await _outcome(session, solved)
    assert (first.score_reward, first.display_reward, first.solved) == (
        59 / 60,
        59 / 60,
        False,
    )
    assert (second.score_reward, second.solved) == (1.0, True)
    page = await _page(client, task, OWNER, 20)
    [total] = page["configurations"]
    assert total["success_count"] == 1 and total["graded_count"] == 2
    assert total["best_reward"] == 1.0


async def test_a_dataset_without_a_row_keeps_reward_as_score_and_pass(session, users):
    """Today's behavior is the default: score is `reward`, solved is `reward >= 1`."""
    task, group = await _public_family(session)
    await _enroll(session, task, "example/unmapped")
    _, trial = await _trial(session, group, task, reward=0.5)
    await _project(session, task)
    outcome = await _outcome(session, trial)
    assert (outcome.score_reward, outcome.solved) == (0.5, False)
    assert (await reward_rows(session, [task.task_id]))[task.task_id] == DEFAULT_ROW


async def test_a_fork_takes_its_original_datasets_row(session, users):
    """A fork has no dataset of its own and inherits the original's reward map row."""
    task, _ = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    fork = Task(
        org="dev-admin",
        name=f"{task.name}-fork",
        version=1,
        digest=_digest("fork"),
        archive_digest=_digest("fork-a"),
        contributor_id=task.contributor_id,
        title="fork",
        domain=task.domain,
        state=task.state,
        provenance=task.provenance,
        forked_from_digest=task.digest,
    )
    session.add(fork)
    await session.flush()
    rows = await reward_rows(session, [fork.task_id, task.task_id])
    assert rows[fork.task_id] == REWARD_MAP_BY_DATASET["datacurve/deep-swe-1-1"]
    assert rows[task.task_id] == rows[fork.task_id]


async def test_a_fork_of_a_fork_takes_the_original_row_beside_its_parent(
    session, users
):
    """A forked from B forked from C, with A and B read together: both reach C's row."""
    original, _ = await _public_family(session)
    await _enroll(session, original, "datacurve/deep-swe-1-1")
    parent = await _fork(session, original, "parent")
    child = await _fork(session, parent, "child")
    rows = await reward_rows(session, [child.task_id, parent.task_id])
    deep_swe = REWARD_MAP_BY_DATASET["datacurve/deep-swe-1-1"]
    assert (rows[child.task_id], rows[parent.task_id]) == (deep_swe, deep_swe)


async def _fork(session, source, suffix):
    """A fork of *source*, recorded as forks are: its digest is the source's."""
    fork = Task(
        org="dev-admin",
        name=f"{source.name}-{suffix}",
        version=1,
        digest=_digest(suffix),
        archive_digest=_digest(f"{suffix}-a"),
        contributor_id=source.contributor_id,
        title=suffix,
        domain=source.domain,
        state=source.state,
        provenance=source.provenance,
        forked_from_digest=source.digest,
    )
    session.add(fork)
    await session.flush()
    return fork


@pytest.mark.parametrize(
    "dataset", ["sldbench/sldbench", "repo2rlenv-scaler/repo2rlenv-scaler"]
)
async def test_a_sentinel_score_after_agent_work_counts_as_a_zero(
    session, users, dataset
):
    """sldbench writes -1 when no law.py was submitted, SCALER for a wrong answer:
    after agent output (production: 647 to 46,993 tokens) the run counts as a 0."""
    task, group = await _public_family(session)
    await _enroll(session, task, dataset)
    _, wrong = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 659))
    _, scored = await _trial(session, group, task, reward=0.75, tokens=(900, 0, 700))
    await _project(session, task)
    zero, good = await _outcome(session, wrong), await _outcome(session, scored)
    assert (zero.score_reward, zero.display_reward, zero.solved) == (0.0, 0.0, False)
    assert zero.eligible and not zero.ungraded
    assert (good.score_reward, good.eligible) == (0.75, True)


async def test_the_start_up_pass_repairs_sentinel_rows_the_old_rule_stored(
    session, users
):
    """A worked -1 stored as ungraded before the rule changed is queued and projected
    by the score worker's start-up pass as a counted 0; a second start finds none."""
    from test_score_projection import _commit, _sessions

    from ge_api.services.score_projection import project_queued, queue_stale_sentinels

    task, group = await _public_family(session)
    await _enroll(session, task, "repo2rlenv-scaler/repo2rlenv-scaler")
    _, wrong = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 659))
    _, silent = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 0))
    await _project(session, task)
    await _commit(session)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == wrong.trial_id)
        .values(eligible=False, ungraded=True, score_reward=None, display_reward=None)
    )
    # The queue rows' own commit projects them, so the count is not this test's check.
    await project_queued(_sessions(session))
    repaired = await _outcome(session, wrong)
    assert (repaired.eligible, repaired.score_reward) == (True, 0.0)
    assert (await _outcome(session, silent)).ungraded
    assert await queue_stale_sentinels(_sessions(session)) == 0


async def test_a_sentinel_score_without_agent_output_leaves_the_run_ungraded(
    session, users
):
    """A -1 whose agent produced no output is not counted, as a no-answer is not."""
    task, group = await _public_family(session)
    await _enroll(session, task, "sldbench/sldbench")
    _, silent = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 0))
    await _project(session, task)
    bad = await _outcome(session, silent)
    assert (bad.score_reward, bad.display_reward, bad.solved) == (None, None, None)
    assert not bad.eligible and bad.ungraded


async def test_rescore_finds_mapped_families_and_reports_before_and_after(
    session, users, monkeypatch, capsys
):
    """Stored grades from before the map (reward 0) are reported against the f2p grade,
    and `--reward-map --requeue` queues exactly the mapped family."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    _, trial = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, trial, DEEP_SWE)
    await _project(session, task)
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(score_reward=0.0, display_reward=0.0)
    )

    mapped = await mapped_families(session)
    assert mapped == {(task.org, task.name): "datacurve/deep-swe-1-1"}
    [delta] = await rescore_report(session_scope_for(session), mapped)
    assert (delta.trials, delta.changed) == (1, 1)
    assert (delta.mean_before, delta.mean_after) == (0.0, 59 / 60)
    assert (delta.solved_before, delta.solved_after) == (0, 0)

    assert await _check(session, monkeypatch, "--reward-map") == 1
    assert (
        "reward_map datacurve/deep-swe-1-1 trials=1 changed=1"
        in capsys.readouterr().out
    )
    # Rows another test in this worker's database left are not this requeue's.
    before = set(
        (await session.execute(sa.select(ScoreRefreshQueue.queue_id))).scalars()
    )
    assert await _check(session, monkeypatch, "--reward-map", "--requeue") == 0
    queued = (
        await session.execute(
            sa.select(ScoreRefreshQueue.task_name).where(
                ScoreRefreshQueue.queue_id.not_in(before)
            )
        )
    ).scalars()
    assert set(queued) == {task.name}


async def test_rescore_reads_each_mapped_family_in_its_own_scope(session, users):
    """Two mapped families are read in two scopes, so one family's transaction never
    holds the other's rows while it is projected."""
    families = {}
    for dataset in ("datacurve/deep-swe-1-1", "hil-bench/hil-bench"):
        task, group = await _public_family(session)
        await _enroll(session, task, dataset)
        await _trial(session, group, task, reward=1.0)
        await _project(session, task)
        families[(task.org, task.name)] = dataset
    scope = session_scope_for(session)
    opened = []

    @asynccontextmanager
    async def counted():
        """The test's scope, noting each transaction the report opens."""
        async with scope() as held:
            opened.append(held)
            yield held

    mapped = await mapped_families(session)
    report = await rescore_report(counted, mapped)

    assert mapped == families
    assert len(opened) == 2
    assert [(delta.key, delta.trials) for delta in report] == [
        ("datacurve/deep-swe-1-1", 1),
        ("hil-bench/hil-bench", 1),
    ]


async def test_the_migration_queues_families_for_the_reward_map(session, users):
    """Upgrading queues every family, so the worker's start-up pass re-projects stored
    pre-map scores through the reward map with no operator requeue."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from test_score_projection import _commit, _sessions

    from ge_api.services.score_projection import project_queued

    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    _, trial = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, trial, DEEP_SWE)
    await _project(session, task)
    await _commit(session)
    # The pre-release schema and the strict score production rows hold.
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values(score_reward=0.0, display_reward=0.0)
    )
    for table in ("trial_outcomes", "job_outcomes"):
        await session.execute(sa.text(f"ALTER TABLE {table} DROP COLUMN solved"))
    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261028_reward_is_a_mean.py"
        )
    )

    def upgrade(connection):
        """Apply the migration on the test's connection."""
        with Operations.context(MigrationContext.configure(connection)):
            revision["upgrade"]()

    await session.run_sync(lambda sync: upgrade(sync.connection()))
    assert await project_queued(_sessions(session)) >= 1
    assert (await _outcome(session, trial)).score_reward == 59 / 60


async def test_family_scopes_a_reward_map_requeue(session, users, monkeypatch):
    """`--family` narrows `--reward-map --requeue` to the mapped family it names."""
    first, first_group = await _public_family(session)
    await _enroll(session, first, "datacurve/deep-swe-1-1")
    await _trial(session, first_group, first, reward=0.0)
    second, second_group = await _public_family(session)
    await _enroll(session, second, "automationbench/automationbench")
    await _trial(session, second_group, second, reward=0.0)
    before = set(
        (await session.execute(sa.select(ScoreRefreshQueue.queue_id))).scalars()
    )

    scope = f"{first.org}/{first.name}"
    assert (
        await _check(
            session, monkeypatch, "--reward-map", "--requeue", "--family", scope
        )
        == 0
    )
    queued = (
        await session.execute(
            sa.select(ScoreRefreshQueue.task_name).where(
                ScoreRefreshQueue.queue_id.not_in(before)
            )
        )
    ).scalars()
    assert set(queued) == {first.name}


async def test_a_mistyped_family_fails_a_reward_map_requeue(
    session, users, monkeypatch, capsys
):
    """`--reward-map` checks each `--family` against the tasks before narrowing, so a
    typo exits 2 instead of requeueing the other families and reporting success."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    await _trial(session, group, task, reward=0.0)

    scope = (f"{task.org}/{task.name}", "nosuch/family")
    args = ("--reward-map", "--requeue", "--family", scope[0], "--family", scope[1])
    assert await _check(session, monkeypatch, *args) == 2
    assert "no task in family nosuch/family" in capsys.readouterr().err


async def test_a_dataset_joined_later_reprojects_the_task_and_its_forks(session, users):
    """A task graded before its DeepSWE membership existed, and a fork graded beside it,
    take the f2p grade when the membership lands, with no operator requeue."""
    from ge_api.services.score_projection import project_pending

    task, group = await _public_family(session)
    fork = await _fork(session, task, "graded-fork")
    _, trial = await _trial(session, group, task, reward=0.0)
    _, forked = await _trial(session, group, fork, reward=0.0, member=False)
    for graded in (trial, forked):
        await _dimensions(session, graded, DEEP_SWE)
    await _project(session, task)
    await _project(session, fork)
    assert (await _outcome(session, forked)).score_reward == 0.0

    await _enroll(session, task, "datacurve/deep-swe-1-1")
    await project_pending(session)

    for graded in (trial, forked):
        assert (await _outcome(session, graded)).score_reward == 59 / 60


async def _pushed_over_fork(session, storage, tmp_path, source):
    """A fork of *source* and a version pushed over it, as `se push` writes one."""
    fork = await _fork(session, source, "line")
    owner = Principal(user_id=fork.contributor_id, role=Role.CONTRIBUTOR)
    bundle = write_bundle(tmp_path / "pushed", name=fork.qualified_name)
    pushed = await ingest_bundle(session, storage, owner, bundle, layered=True)
    return fork, pushed.task


async def test_a_dataset_joined_later_reprojects_a_version_pushed_over_a_fork(
    session, users, bundle_storage, tmp_path
):
    """A pushed version holds its fork's lineage, so the original's membership reaches
    its trials though the fork's first version never ran."""
    from ge_api.services.score_projection import project_pending

    task, group = await _public_family(session)
    _, pushed = await _pushed_over_fork(session, bundle_storage, tmp_path, task)
    assert (pushed.version, pushed.forked_from_digest) == (2, task.digest)
    _, trial = await _trial(session, group, pushed, reward=0.0, member=False)
    await _dimensions(session, trial, DEEP_SWE)
    await _project(session, pushed)
    assert (await _outcome(session, trial)).score_reward == 0.0

    await _enroll(session, task, "datacurve/deep-swe-1-1")
    await project_pending(session)

    assert (await _outcome(session, trial)).score_reward == 59 / 60


async def test_a_pushed_version_keeps_its_row_when_the_forks_first_version_goes(
    session, users, bundle_storage, tmp_path
):
    """Deleting a fork's v1 leaves the pushed version its original's reward row."""
    task, _ = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    fork, pushed = await _pushed_over_fork(session, bundle_storage, tmp_path, task)

    await remove_version(session, fork)

    rows = await reward_rows(session, [pushed.task_id])
    assert rows[pushed.task_id] == REWARD_MAP_BY_DATASET["datacurve/deep-swe-1-1"]


async def test_the_migration_fills_lineage_and_reprojects_a_pushed_version(
    session, users
):
    """A version pushed before writers kept lineage takes it from its line, and its
    stored grade is re-projected with no operator requeue."""
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from test_score_projection import _commit, _sessions

    from ge_api.services.score_projection import project_queued

    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    fork = await _fork(session, task, "old-push")
    pushed = Task(
        org=fork.org,
        name=fork.name,
        version=2,
        digest=_digest("old-push-v2"),
        archive_digest=_digest("old-push-v2-a"),
        contributor_id=fork.contributor_id,
        title="old push",
        domain=fork.domain,
        state=fork.state,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    session.add(pushed)
    await session.flush()
    _, trial = await _trial(session, group, pushed, reward=0.0, member=False)
    await _dimensions(session, trial, DEEP_SWE)
    await _project(session, pushed)
    assert (await _outcome(session, trial)).score_reward == 0.0
    await _commit(session)
    revision = run_path(
        str(
            Path(__file__).parents[1]
            / "migrations/versions/20261031_fork_versions_keep_lineage.py"
        )
    )

    def upgrade(connection):
        """Apply the migration on the test's connection."""
        with Operations.context(MigrationContext.configure(connection)):
            revision["upgrade"]()

    await session.run_sync(lambda sync: upgrade(sync.connection()))
    await session.refresh(pushed)
    assert pushed.forked_from_digest == task.digest
    assert await project_queued(_sessions(session)) >= 1
    outcome = await _outcome(session, trial)
    await session.refresh(outcome)
    assert outcome.score_reward == 59 / 60

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(Task)
                .where(Task.task_id == pushed.task_id)
                .values(forked_from_digest=None)
            )


async def test_a_pipeline_run_naming_a_mapped_family_reprojects_its_members(
    session, users
):
    """A publication linked to a mapped pipeline family after its member was graded
    re-projects the member through that family's row."""
    from uuid import uuid4

    from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
    from ge_api.services.score_projection import project_pending

    task, group = await _public_family(session)
    publication = await _enroll(session, task, "example/compose-swe-a")
    _, trial = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, trial, {"pass_fraction": 0.5, "resolved": 0.0})
    await _project(session, task)
    assert (await _outcome(session, trial)).score_reward == 0.0

    definition = DatasetPipelineDefinition(
        definition_id=uuid4(),
        catalog_dataset_id="example/compose-swe-a",
        dataset_root="example/compose-swe-a",
        tasks_path="example/compose-swe-a/tasks",
        manifest_path="example/compose-swe-a/tasks/dataset.toml",
        task_index_path="example/compose-swe-a/task-index.json",
        source_id="example/source",
        source_revision="release-1",
        family="compose-swe",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest=_digest("mapping"),
        catalog_digest=_digest("catalog"),
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    session.add(
        DatasetPipelineRun(
            run_id=uuid4(),
            definition_id=definition.definition_id,
            workflow_id=f"dataset-publish-{publication}",
            status="succeeded",
            stage="complete",
            requested_by=users["admin"],
            conversion_identity=_digest(str(publication)),
            publication_dataset_id=publication,
            replay_verified=True,
        )
    )
    await session.flush()
    await project_pending(session)

    stored = await _outcome(session, trial)
    assert (stored.score_reward, stored.solved) == (0.5, False)


async def test_trial_summaries_show_the_declared_score_dimension(session, users):
    """A DeepSWE run lists its f2p fraction, not the resolved flag, as its grade."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    _, trial = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, trial, DEEP_SWE)
    assert (await trial_reward_summaries(session, [trial.trial_id])) == {
        trial.trial_id: ("f2p", 59 / 60)
    }


async def test_run_rows_and_trial_lists_carry_the_grade_and_solved_flag(
    client, session, users
):
    """A run list row and the task's trial list show 59 of 60 as 0.98, not solved; the
    job's stored best is the same grade, never the literal `reward` of 0."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    job, almost = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, almost, DEEP_SWE)
    await _project(session, task)

    stored = await session.scalar(
        sa.select(JobOutcome)
        .where(JobOutcome.job_id == job.job_id)
        .execution_options(populate_existing=True)
    )
    [row] = (await _page(client, task, OWNER, 20))["items"]
    assert (stored.best_display_reward, row["best_reward"]) == (59 / 60, 59 / 60)
    assert (stored.solved, row["solved"]) == (False, False)
    listed = await client.get(f"/trials?task_id={task.task_id}", headers=as_user(OWNER))
    assert listed.status_code == 200, listed.text
    [trial] = listed.json()["items"]
    assert (trial["reward"], trial["solved"]) == (59 / 60, False)


async def test_every_trial_read_shows_a_sentinel_as_the_projection_stores_it(
    client, session, users
):
    """The trial list, detail and Analyze snapshot show a worked -1 as 0.00 and an
    unworked one as no grade, as the projection stores them, never -1.00."""
    task, group = await _public_family(session)
    await _enroll(session, task, "repo2rlenv-scaler/repo2rlenv-scaler")
    _, wrong = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 659))
    _, silent = await _trial(session, group, task, reward=-1.0, tokens=(900, 0, 0))
    await _project(session, task)
    assert (
        await trial_reward_summaries(session, [wrong.trial_id, silent.trial_id])
    ) == {wrong.trial_id: ("reward", 0.0), silent.trial_id: (None, None)}
    for trial, expected in ((wrong, (0.0, False)), (silent, (None, None))):
        detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
        assert detail.status_code == 200, detail.text
        assert (detail.json()["reward"], detail.json()["solved"]) == expected
        gradings = await client.get(
            f"/trials/{trial.trial_id}/gradings", headers=as_user(OWNER)
        )
        assert gradings.status_code == 200, gradings.text
        assert gradings.json()[0]["reward"] == expected[0]
    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(wrong.trial_id), str(silent.trial_id)]},
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    snapshots = response.json()["trials"]
    assert (
        snapshots[str(wrong.trial_id)]["reward"],
        snapshots[str(wrong.trial_id)]["solved"],
    ) == (0.0, False)
    assert snapshots[str(silent.trial_id)]["reward"] is None


async def test_trial_detail_carries_the_solved_flag(client, session, users):
    """GET /trials/{id} says 59 of 60 f2p tests is not solved, as the list does."""
    task, group = await _public_family(session)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    _, almost = await _trial(session, group, task, reward=0.0)
    await _dimensions(session, almost, DEEP_SWE)
    await _project(session, task)
    detail = await client.get(f"/trials/{almost.trial_id}", headers=as_user(OWNER))
    assert detail.status_code == 200, detail.text
    assert (detail.json()["reward"], detail.json()["solved"]) == (59 / 60, False)


async def test_analyze_snapshots_carry_the_pass_verdict(client, session, users):
    """A mapped trial's Analyze snapshot carries the pass verdict beside its mean, so
    Analyze counts it solved where the leaderboard does."""
    task, group = await _public_family(session)
    await _enroll(session, task, "dolphinbench/dolphinbench")
    _, trial = await _trial(session, group, task, reward=0.8)
    await _dimensions(session, trial, {"all_pass": 1.0})

    response = await client.post(
        "/observability/trials",
        json={"trial_ids": [str(trial.trial_id)]},
        headers=as_user(OWNER),
    )

    assert response.status_code == 200, response.text
    snapshot = response.json()["trials"][str(trial.trial_id)]
    assert (snapshot["reward"], snapshot["solved"]) == (0.8, True)
