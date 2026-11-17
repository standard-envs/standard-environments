"""A model setup's stored row is a board like Standard's: a row per model group, served
by Zero only to its readers, and built once for setups saved before rows were stored."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board import THREE, _launch, _scored
from test_analyze_board_public import _dataset, _round
from test_custom_benchmark_rounds_api import (
    FINISHED,
    OWNER,
    STRANGER,
    _benchmark,
    _trial,
)
from test_dataset_reads_api import _digest, _run, _score
from test_leaderboard_model_lifetime import _setup
from test_watched_groups import _slot

from ge_api.db import background
from ge_api.db.tables import (
    AnalyzeBoardTrial,
    AnalyzeDatasetModelStats,
    AnalyzeGroupStats,
    AnalyzeModelStats,
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    LeaderboardModelSettings,
    RunGroupTask,
    ScoreRefreshQueue,
    Task,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import analyze_parts, score_projection
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services import leaderboard_model_refresh as refresh
from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.services.analyze_stats import (
    mark_dataset_boards,
    read_dataset_stats,
    zero_readable_boards,
)
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.leaderboard_model_groups import (
    allowed_setup_page_ids,
    reads_stored_setup,
)
from ge_api.services.leaderboard_model_refresh import (
    backfill_model_setups,
    mark_setups,
    rebuild_model_group_settings,
)
from ge_api.services.model_setup_tables import setup_kind
from ge_api.testing import (
    as_user,
    build_setup,
    drain_score_queue,
    statement_log,
    stored_setup,
    worker_sessions,
)
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.models.task import TaskVisibility
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus


async def test_two_groups_of_one_model_are_two_board_rows(session, users):
    """Groups of the same model share a configuration id, yet each keeps its own row."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    configurations = board["configurations"]
    assert [c["name"] for c in configurations] == ["First model", "Second model"]
    assert len({c["id"] for c in configurations}) == 1
    assert len({c["key"] for c in configurations}) == 2
    # Each row names its saved group by id too, which a rename leaves unchanged.
    saved = {
        g.name: str(g.group_id)
        for g in (await groups.read_model_settings(session, context)).groups
    }
    assert {c["name"]: c["group_id"] for c in configurations} == saved


async def test_an_errored_attempt_counts_for_the_groups_whose_versions_ran(
    session, users
):
    """Two groups of one model over different task versions share its configuration,
    so an error on version 2 counts for the group whose samples ran version 2 alone."""
    benchmark, tasks, run = await _scored(session)
    later = Task(
        org=tasks[0].org,
        name=tasks[0].name,
        version=2,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Task 0, version 2",
    )
    session.add(later)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=run.group_id,
            ordinal=len(tasks),
            task_id=later.task_id,
            task_digest=later.digest,
            archive_digest=later.archive_digest,
        )
    )
    after = FINISHED + timedelta(minutes=5)
    await _trial(session, run, later, model="model-a", reward=1.0, finished_at=after)
    _, agent = await _trial(
        session, run, later, model="model-a", reward=None, finished_at=after
    )
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    window = {
        "model_provider": "openai",
        "model_name": "model-a",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "harness_versions": {"codex": ["1.0.0"]},
    }
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(), name="v1", task_version_to=1, **window
                ),
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(), name="v2", task_version_to=2, **window
                ),
            ],
        ),
    )
    await drain_score_queue(session)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    keys = {c["name"]: c["key"] for c in board["configurations"]}
    failed = {r["config"] for r in board["outcomes"] if r["outcome_class"] == "failed"}
    assert failed == {keys["v2"]}


async def _error_on_a_version_only_the_other_group_sampled(session):
    """model-a errors on version 2 of the first task, which only model-b sampled, and
    both are saved as model groups whose windows admit it."""
    benchmark, tasks, run = await _scored(session)
    later = Task(
        org=tasks[0].org,
        name=tasks[0].name,
        version=2,
        digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        archive_digest=f"sha256:{uuid4().hex}{uuid4().hex}",
        contributor_id=OWNER,
        title="Task 0, version 2",
    )
    session.add(later)
    await session.flush()
    session.add(
        RunGroupTask(
            group_id=run.group_id,
            ordinal=len(tasks),
            task_id=later.task_id,
            task_digest=later.digest,
            archive_digest=later.archive_digest,
        )
    )
    after = FINISHED + timedelta(minutes=5)
    await _trial(session, run, later, model="model-b", reward=1.0, finished_at=after)
    _, agent = await _trial(
        session, run, later, model="model-a", reward=None, finished_at=after
    )
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    window = {
        "model_provider": "openai",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 2,
        "harness_versions": {"codex": ["1.0.0"]},
    }
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(), name=name, model_name=name, **window
                )
                for name in ("model-a", "model-b")
            ],
        ),
    )
    await drain_score_queue(session)
    return benchmark, tasks, run, context


async def test_an_error_counts_on_an_admitted_version_another_group_sampled(
    session, users
):
    """A group's error on a version its window admits counts once any group sampled
    that version, as a Standard row's does; its own samples need not include it."""
    _, _, _, context = await _error_on_a_version_only_the_other_group_sampled(session)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    keys = {c["name"]: c["key"] for c in board["configurations"]}
    failed = {r["config"] for r in board["outcomes"] if r["outcome_class"] == "failed"}
    assert failed == {keys["model-a"]}


async def _attempts(session, board):
    """The errored attempts a board stores, as (configuration key, trial)."""
    return {
        (row.config_key, row.trial_id)
        for row in await session.scalars(
            sa.select(AnalyzeBoardTrial)
            .where(AnalyzeBoardTrial.board_id == board, AnalyzeBoardTrial.attempt)
            .execution_options(populate_existing=True)
        )
    }


async def _score_one_more(session, benchmark, run, task, model, rebuild=True):
    """Score one more attempt of *model* on *task* in *run* while another of its jobs
    is still running, and run the owner's pass over it unless *rebuild* is off."""
    going, _ = await _trial(session, run, task, model="model-g")
    going.status = RunStatus.RUNNING
    await _slot(session, run, task, going, target=1)
    job, _ = await _trial(
        session,
        run,
        task,
        model=model,
        reward=0.5,
        finished_at=FINISHED + timedelta(minutes=9),
    )
    await _slot(session, run, task, job)
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    if rebuild:
        await rebuild_owner(
            worker_sessions(session), "benchmark", benchmark.benchmark_id
        )


async def test_a_job_scored_under_a_model_groups_data_mark_reaches_its_board(
    session, users
):
    """A going run's job scores while a model group's data mark stands: the owner's
    passes leave no mark and store what a whole build of the same trials stores."""
    (
        benchmark,
        tasks,
        run,
        context,
    ) = await _error_on_a_version_only_the_other_group_sampled(session)
    board = (await stored_setup(session, context.row)).board_id
    owner, sessions = benchmark.benchmark_id, worker_sessions(session)
    await mark_setups(session, "benchmark", [context.row.id])
    await _score_one_more(session, benchmark, run, tasks[1], "model-a", rebuild=False)
    [(_, why)] = (await analyze_parts.marks_of(session, [board])).values()
    assert why == "data"
    assert (await rebuild_owner(sessions, "benchmark", owner)).again
    [(_, why)] = (await analyze_parts.marks_of(session, [board])).values()
    assert why == "score"
    built = await analyze_parts.read_document(session, board)
    with statement_log(session) as statements:
        assert (
            await rebuild_owner(sessions, "benchmark", owner)
            == analyze_parts.RebuildPass()
        )
    # The run is still going, so the pass holds the board's statistics.
    assert not [s for s in statements if "FROM cells a JOIN cells b" in s]
    # The board keeps its score mark for the page; the setup itself is built.
    [(_, why)] = (await analyze_parts.marks_of(session, [board])).values()
    assert why == "score"
    await session.refresh(context.row)
    assert not context.row.dirty
    assert await analyze_parts.read_document(session, board) == built


async def test_a_going_run_keeps_an_error_on_a_version_another_group_sampled(
    session, users
):
    """A job of a run still going recalculates one model group, yet its errors count
    on the versions every group sampled, as a whole build counts them."""
    (
        benchmark,
        tasks,
        run,
        context,
    ) = await _error_on_a_version_only_the_other_group_sampled(session)
    board = (await stored_setup(session, context.row)).board_id
    before = await _attempts(session, board)
    assert before
    await _score_one_more(session, benchmark, run, tasks[1], "model-a")
    assert await _attempts(session, board) == before


async def test_a_going_run_keeps_an_error_in_a_run_another_row_sampled(session, users):
    """On a Standard board a row's errors count in the runs any row sampled: model-a
    only errored in the second launch, which model-b's samples put on the board."""
    benchmark, tasks, run = await _scored(session)
    second = await _launch(session, benchmark, tasks, tasks)
    after = FINISHED + timedelta(minutes=5)
    for task in tasks:
        await _trial(
            session, second, task, model="model-b", reward=1.0, finished_at=after
        )
    _, agent = await _trial(
        session, second, tasks[0], model="model-a", reward=None, finished_at=after
    )
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    board = await session.scalar(
        sa.select(AnalyzeGroupStats.board_id).where(
            AnalyzeGroupStats.benchmark_id == benchmark.benchmark_id
        )
    )
    before = await _attempts(session, board)
    assert agent.trial_id in {trial for _, trial in before}
    await _score_one_more(session, benchmark, run, tasks[1], "model-a")
    assert await _attempts(session, board) == before
    # The run is still going, so the board is held and keeps its score mark.
    [(_, why)] = (await analyze_parts.marks_of(session, [board])).values()
    assert why == "score"


async def test_a_dataset_groups_errors_stay_inside_its_version_window(session, users):
    """A dataset names every version of a task by the one it pins, so a v1-only group
    takes no error that ran on v2, though its v1 sample carries the same task id."""
    dataset, [first], _ = await _dataset(session, tasks=1)
    later = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest=_digest("later"),
        archive_digest=_digest("later-archive"),
        contributor_id=first.contributor_id,
        title="Task, version 2",
        domain=first.domain,
        state=first.state,
        provenance=first.provenance,
    )
    later.visibility = first.visibility
    session.add(later)
    await session.flush()
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id == dataset)
        .values(task_id=later.task_id, task_digest=later.digest)
    )
    await _round(session, [first], rewards=(0.7,))
    errored = await _score(
        session,
        await _run(session, later, status=RunStatus.FAILED),
        later,
        seed="errored",
        config_version="1.0.0",
        status=RewardStatus.ERRORED,
        finished_at=FINISHED + timedelta(hours=1),
    )
    admin = User(user_id=str(uuid4()), role=Role.ADMIN)
    session.add(admin)
    await session.flush()
    owner = groups.ModelGroupOwner(
        dataset, Principal(user_id=admin.user_id, role=admin.role), kind="public"
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[later.task_id],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="First version",
                    model_provider="openai",
                    model_name="gpt-test",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
            ],
        ),
    )
    await drain_score_queue(session)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    [config] = board["configurations"]
    assert str(errored.trial_id) not in config["trial_ids"]
    assert {r["outcome_class"] for r in board["outcomes"]} == {"scored"}


async def test_a_model_board_keeps_a_task_one_group_only_failed_in_its_failure_field(
    session, users
):
    """A task one group only failed stays out of the reward field, which needs every
    group's reward, and in the failure field, which every attempt records."""
    rewards = {**THREE, "model-c": (0.9, 0.1, None)}
    benchmark, tasks, run = await _scored(session, rewards)
    _, agent = await _trial(
        session,
        run,
        tasks[2],
        model="model-c",
        reward=None,
        finished_at=FINISHED + timedelta(minutes=5),
    )
    agent.harbor_payload = {**agent.harbor_payload, ATTEMPT_OUTCOME_KEY: "failed"}
    await session.flush()
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name=name,
                    model_name=name,
                    model_provider="openai",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
                for name in ("model-a", "model-b", "model-c")
            ],
        ),
    )
    await drain_score_queue(session)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    failed_only = f"{tasks[2].org}/{tasks[2].name}"
    by_key = {}
    for r in board["task_field"]:
        by_key.setdefault(r["key"], {})[r["task"]] = r["n"]
    assert failed_only not in by_key["reward"] and len(by_key["reward"]) == 2
    assert by_key["agent_failure"][failed_only] == 3


async def test_an_unfinished_model_group_keeps_every_attempt_on_its_board(
    session, users
):
    """A model group with no complete round stays incomplete on its stored board and
    counts every attempt, a task's later one included, as a Standard board does."""
    benchmark, tasks, run = await _scored(session, {"model-a": (0.9, None)})
    _, later = await _trial(
        session,
        run,
        tasks[0],
        model="model-a",
        reward=0.2,
        finished_at=FINISHED + timedelta(minutes=5),
    )
    await session.flush()
    await drain_score_queue(session)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name="model-a",
                    model_name="model-a",
                    model_provider="openai",
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=1,
                    harness_versions={"codex": ["1.0.0"]},
                )
            ],
        ),
    )
    await drain_score_queue(session)
    stored = await stored_setup(session, context.row)
    board = await analyze_parts.read_document(session, stored.board_id)
    [row] = board["configurations"]
    assert row["complete"] is False and row["tasks"] == 1
    assert str(later.trial_id) in row["trial_ids"] and len(row["trial_ids"]) == 2


async def _granted(session, contexts, principal):
    """The names of the setups whose stored board Zero would serve this reader."""
    boards = {
        name: (await stored_setup(session, context.row)).board_id
        for name, context in contexts.items()
    }
    granted = await zero_readable_boards(session, principal, set(boards.values()))
    return {name for name, board in boards.items() if board in granted}


async def test_zero_serves_a_benchmark_model_board_to_its_owner_alone(session, users):
    """A benchmark setup's board goes to the benchmark owner alone, as Standard's does
    (other readers read REST), and a public dataset setup's to everyone."""
    actor, benchmark = await _setup(session, "benchmark")
    _, public = await _setup(session, "public")
    contexts = {"benchmark": benchmark, "public": public}
    for principal, expected in (
        (Principal(user_id=OWNER, role=Role.CONTRIBUTOR), {"benchmark", "public"}),
        (Principal(user_id=actor.user_id, role=actor.role), {"public"}),
        (Principal(user_id=STRANGER, role=Role.CONTRIBUTOR), {"public"}),
    ):
        assert await _granted(session, contexts, principal) == expected


async def test_zero_serves_a_personal_model_board_to_its_creator_alone(session, users):
    """A personal dataset setup's board goes only to the reader who saved it."""
    creator, personal = await _setup(session, "custom")
    contexts = {"personal": personal}
    owner = Principal(user_id=creator.user_id, role=creator.role)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await _granted(session, contexts, owner) == {"personal"}
    assert await _granted(session, contexts, stranger) == set()


async def test_dataset_model_page_is_not_served_over_a_task_the_reader_cannot_see(
    session, users
):
    """A dataset setup's page names its compared tasks, so a reader who can no longer
    see one reads it live, as on a benchmark and as Zero's board grant rules."""
    _, public = await _setup(session, "public")
    stored = await stored_setup(session, public.row)
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    assert await reads_stored_setup(session, stranger, None, stored)
    task = await session.get(Task, stored.task_ids[0])
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert not await reads_stored_setup(session, stranger, None, stored)


async def test_dataset_model_board_is_not_granted_over_a_task_the_reader_cannot_see(
    session, users
):
    """Zero grants a dataset setup's board by its page's rule, so a selected task the
    reader cannot see withholds it even when none of its trials was counted."""
    _, public = await _setup(session, "public")
    stored = await stored_setup(session, public.row)
    assert not stored.trial_ids
    stranger = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    board = {stored.board_id}
    assert await zero_readable_boards(session, stranger, board) == board
    task = await session.get(Task, stored.task_ids[0])
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert await zero_readable_boards(session, stranger, board) == set()


async def test_a_setup_whose_build_stores_no_page_reads_live_and_stays_unmarked(
    session, users
):
    """A rebuild that stores nothing (here the benchmark owner left) is not marked
    again by the next read, so reads do not write a mark and rebuild it each time."""
    _, context = await _setup(session, "benchmark")
    (await session.get(User, OWNER)).is_active = False
    await build_setup(session, context.row)
    await session.flush()
    assert await stored_setup(session, context.row) is None
    assert not context.row.dirty and context.row.computed_at is not None
    assert (await groups.model_group_page(session, context)).total == 2
    await session.flush()
    await session.refresh(context.row)
    assert not context.row.dirty
    assert await stored_setup(session, context.row) is None


@pytest.mark.parametrize(
    ("audience", "table"),
    [("benchmark", AnalyzeModelStats), ("public", AnalyzeDatasetModelStats)],
)
async def test_a_never_built_setup_answers_building_and_the_backfill_marks_it(
    session, users, monkeypatch, audience, table
):
    """KD2: a setup with no stored page scores nothing and its GET writes nothing: it
    says Building, and the score worker's start-up backfill marks and asks for it."""
    from ge_api.services.analyze_rebuild import REBUILD_KEY

    _, context = await _setup(session, audience)
    await session.execute(sa.delete(table).where(table.settings_id == context.row.id))
    context.row.computed_at = None
    await session.flush()
    assert not context.row.dirty

    async def scores_nothing(*_args, **_kwargs):
        """Fail the read if it scores evidence live."""
        raise AssertionError("a Building read scored evidence")

    monkeypatch.setattr(groups, "score_samples", scores_nothing)
    session.sync_session.info.pop(REBUILD_KEY, None)
    with statement_log(session) as statements:
        page = await groups.model_group_page(session, context)
    assert page.building and page.items == [] and page.total == 0
    assert page.benchmark_id == context.owner.owner_id
    writes = ("INSERT", "UPDATE", "DELETE")
    assert not [s for s in statements if s.lstrip().upper().startswith(writes)]
    assert not session.sync_session.info.get(REBUILD_KEY)
    await session.refresh(context.row)
    assert not context.row.dirty

    assert await backfill_model_setups(worker_sessions(session)) == 1
    await session.refresh(context.row)
    assert context.row.dirty


async def test_a_standard_group_save_leaves_dataset_model_setups_unmarked(
    session, users
):
    """A Standard group save changes nothing a model setup reads, so its stored page
    keeps serving; a publish, which can change the members, still marks it."""
    _, public = await _setup(session, "public")
    stored = await stored_setup(session, public.row)
    dataset = public.owner.owner_id
    await mark_dataset_boards(session, dataset, {uuid4()})
    await session.refresh(public.row)
    assert not public.row.dirty
    assert not await analyze_parts.marks_of(session, [stored.board_id])
    await mark_dataset_boards(session, dataset)
    await session.refresh(public.row)
    assert public.row.dirty
    assert await analyze_parts.marks_of(session, [stored.board_id])


async def test_saving_no_groups_stops_the_old_page_before_its_rebuild(session, users):
    """A save that removes every group marks the stored board by definition, so the
    old groups are not served while the rebuild that drops the row is pending."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await stored_setup(session, context.row)
    current = await groups.read_model_settings(session, context)
    context = await groups.write_model_settings(
        session,
        context,
        groups.LeaderboardModelSettingsWrite(
            version=current.version, task_ids=current.task_ids, groups=[]
        ),
    )
    assert await analyze_parts.marks_of(session, [stored.board_id])
    assert (await groups.model_group_page(session, context)).total == 0


async def test_dropping_a_compared_member_stops_zero_serving_the_old_page(
    session, users
):
    """A member change marks a benchmark's setups by definition, as it marks Standard's
    saved groups, so Zero stops granting the old page while the REST read refuses it."""
    _, context = await _setup(session, "benchmark", evidence=True)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    settings_id = context.row.id
    assert await allowed_setup_page_ids(session, owner, settings_id, "benchmark")
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == context.owner.owner_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    await set_member_order(session, owner, context.owner.owner_id, members[1:], members)
    assert await allowed_setup_page_ids(session, owner, settings_id, "benchmark") == []


async def test_backfill_marks_each_unstored_setup_once(session, users):
    """A setup saved before rows were stored gets its placeholder and mark once."""
    _, benchmark = await _setup(session, "benchmark")
    _, public = await _setup(session, "public")
    for table, context in (
        (AnalyzeModelStats, benchmark),
        (AnalyzeDatasetModelStats, public),
    ):
        await session.execute(
            sa.delete(table).where(table.settings_id == context.row.id)
        )
        # As the migration leaves a setup saved before rows were stored: never built.
        context.row.computed_at = None
    await session.flush()
    sessions = worker_sessions(session)
    assert await backfill_model_setups(sessions) == 2
    for context in (benchmark, public):
        await session.refresh(context.row)
        assert context.row.dirty
        stored = await stored_setup(session, context.row)
        assert stored is not None and stored.page is None
        assert await analyze_parts.marks_of(session, [stored.board_id])
    assert await backfill_model_setups(sessions) == 0


async def test_backfill_leaves_a_setup_whose_build_stored_nothing(session, users):
    """A setup whose rebuild stored nothing (its owner left) was built, so the score
    worker's start does not mark it again; only a change does."""
    _, context = await _setup(session, "benchmark")
    (await session.get(User, OWNER)).is_active = False
    await build_setup(session, context.row)
    await session.flush()
    assert await stored_setup(session, context.row) is None
    assert await backfill_model_setups(worker_sessions(session)) == 0
    await session.refresh(context.row)
    assert not context.row.dirty


async def test_a_stored_model_page_reads_its_score_state_before_the_page(
    session, users, monkeypatch
):
    """A queue drained between the page read and its flags would label the older page
    current; the flags come first, as on Standard's stored page."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await stored_setup(session, context.row)
    assert stored.computed_at is not None
    assert not await analyze_parts.marks_of(session, [stored.board_id])
    task = await session.get(Task, stored.task_ids[0])
    queued = ScoreRefreshQueue(task_org=task.org, task_name=task.name)
    session.add(queued)
    await session.flush()
    readable = groups.reads_stored_setup
    drained = []

    async def drained_meanwhile(*args, **kwargs):
        """The rebuild's commit, landing after the page read and before the flags."""
        await session.delete(queued)
        await session.flush()
        drained.append(True)
        return await readable(*args, **kwargs)

    monkeypatch.setattr(groups, "reads_stored_setup", drained_meanwhile)
    page = await groups.model_group_page(session, context)
    assert drained and page.computed_at == stored.computed_at
    assert page.scores_updating


@pytest.mark.parametrize("audience", ["benchmark", "public"])
async def test_stored_model_flags_follow_the_queue_and_the_mark(
    session, users, audience
):
    """A model setup's stored flags follow the score queue and its board's mark, as
    Standard's stored page flags do, so a Zero-served page says it is updating."""
    _, context = await _setup(session, audience, evidence=True)
    await session.execute(
        sa.text(
            "SET CONSTRAINTS stored_page_flags, stored_page_mark_flag_insert,"
            " stored_page_mark_flag_delete IMMEDIATE"
        )
    )
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (False, False)
    task = await session.get(Task, stored.task_ids[0])
    queued = ScoreRefreshQueue(
        task_org=task.org, task_name=task.name, failed_at=sa.func.now()
    )
    session.add(queued)
    await session.flush()
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (False, True)
    await session.delete(queued)
    await session.flush()
    await analyze_parts.mark_boards(session, [stored.board_id])
    await session.flush()
    stored = await stored_setup(session, context.row)
    assert (stored.scores_updating, stored.scores_stale) == (True, False)


@pytest.mark.parametrize("why", ["data", "definition"])
@pytest.mark.parametrize("audience", ["benchmark", "public"])
async def test_scores_gathered_under_a_setups_stronger_mark_get_its_next_pass(
    session, users, audience, why
):
    """A setup's whole build leaves the scores gathered under its data or definition
    mark as a score mark, and stays marked for the pass that takes them (both kinds)."""
    _, context = await _setup(session, audience, evidence=True)
    stored = await stored_setup(session, context.row)
    kind, setup = setup_kind(context.row), context.row.id
    owner = context.row.custom_benchmark_id or context.row.dataset_id
    task = await session.get(Task, stored.task_ids[0])
    await mark_setups(session, kind, [setup], why)
    scored = [(task.org, task.name, [])]
    await mark_setups(session, kind, [setup], analyze_parts.SCORE, scored)
    sessions = worker_sessions(session)
    assert (await rebuild_model_group_settings(sessions, kind, owner)).again
    marks = await analyze_parts.marks_of(session, [stored.board_id])
    assert [why for _, why in marks.values()] == ["score"]
    assert (
        await rebuild_model_group_settings(sessions, kind, owner)
        == analyze_parts.RebuildPass()
    )
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}
    await session.refresh(context.row)
    assert not context.row.dirty


async def test_a_job_marks_a_setup_without_waiting_for_its_build(
    isolated_engine, monkeypatch
):
    """A scoring commit's mark of a setup's row commits while the setup's build is still
    running, and the build then leaves the setup dirty for the pass after."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR, display_name="Owner"))
        await seed.flush()
        benchmark, _ = await _benchmark(seed, 1)
        setup = LeaderboardModelSettings(
            custom_benchmark_id=benchmark.benchmark_id,
            kind="benchmark",
            created_by=OWNER,
            definition={},
        )
        seed.add(setup)
        await seed.commit()
    started, release = asyncio.Event(), asyncio.Event()

    async def a_long_build(_session, _settings):
        """Stand in for the build: say it began, then run until released."""
        started.set()
        await release.wait()

    monkeypatch.setattr(refresh, "store_model_group_settings", a_long_build)
    owner = benchmark.benchmark_id
    building = asyncio.create_task(
        rebuild_model_group_settings(factory, "benchmark", owner)
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    try:
        async with factory() as job:
            await asyncio.wait_for(mark_setups(job, "benchmark", [setup.id]), timeout=3)
            await asyncio.wait_for(job.commit(), timeout=3)
    finally:
        release.set()
    assert (await building).again
    async with factory() as after:
        row = await after.get(LeaderboardModelSettings, setup.id)
        assert row.dirty and row.computed_at is not None


@pytest.mark.parametrize("moved", ["a score", "its row"])
async def test_a_setup_changed_while_its_build_runs_stays_dirty(
    session, users, monkeypatch, moved
):
    """A build holds no lock on its setup's row, so a score or a write of the row can
    land while it runs: the setup stays dirty and the pass asks for another."""
    _, context = await _setup(session, "benchmark", evidence=True)
    stored = await stored_setup(session, context.row)
    setup, owner = context.row.id, context.row.custom_benchmark_id
    task = await session.get(Task, stored.task_ids[0])
    await mark_setups(session, "benchmark", [setup])
    store = refresh.store_model_group_settings

    async def changed_meanwhile(inner, settings):
        """The other commit, landing once the build has stored its page."""
        await store(inner, settings)
        if moved == "a score":
            scored = [(task.org, task.name, [])]
            await mark_setups(session, "benchmark", [setup], "score", scored)
        else:
            await session.execute(
                sa.update(LeaderboardModelSettings)
                .where(LeaderboardModelSettings.id == setup)
                .values(updated_at=sa.func.clock_timestamp())
            )

    monkeypatch.setattr(refresh, "store_model_group_settings", changed_meanwhile)
    sessions = worker_sessions(session)
    assert (await rebuild_model_group_settings(sessions, "benchmark", owner)).again
    await session.refresh(context.row)
    assert context.row.dirty and context.row.computed_at is not None
    monkeypatch.setattr(refresh, "store_model_group_settings", store)
    assert (
        await rebuild_model_group_settings(sessions, "benchmark", owner)
        == analyze_parts.RebuildPass()
    )
    await session.refresh(context.row)
    assert not context.row.dirty
    assert await analyze_parts.marks_of(session, [stored.board_id]) == {}


async def test_a_build_takes_the_setups_lock_and_never_its_row(session, users):
    """A setup's builds take turns on the setup's lock and ask for no lock on its row,
    which every scoring commit writes."""
    _, context = await _setup(session, "benchmark", evidence=True)
    owner = context.row.custom_benchmark_id
    await mark_setups(session, "benchmark", [context.row.id])
    with statement_log(session) as statements:
        await rebuild_model_group_settings(worker_sessions(session), "benchmark", owner)
    assert [s for s in statements if "pg_advisory_xact_lock" in s]
    assert not [
        s for s in statements if "leaderboard_model_settings" in s and "FOR UPDATE" in s
    ]


async def _board_reads(client, path, settings_id, user):
    """The board and status reads a model setup's Analyze page makes, as `user`."""
    params = {"settings_id": str(settings_id)}
    return [
        await client.get(f"{path}{suffix}", params=params, headers=as_user(user))
        for suffix in ("/analyze", "/analyze/status")
    ]


async def test_a_benchmark_setup_board_reads_under_its_leaderboard_rule(
    client, session, users
):
    """The benchmark's readers read the setup's stored board and status; a stranger and
    a setup another owner saved are refused as a missing board is."""
    _, context = await _setup(session, "benchmark", evidence=True)
    _, public = await _setup(session, "public")
    benchmark_id = context.row.custom_benchmark_id
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark_id,
            user_id="dev-lab",
            can_edit=False,
            granted_by=OWNER,
        )
    )
    await session.flush()
    stored = await stored_setup(session, context.row)
    path = f"/custom-benchmarks/{benchmark_id}"
    for user in (OWNER, "dev-lab"):
        board, status = await _board_reads(client, path, context.row.id, user)
        assert board.status_code == status.status_code == 200, board.text
        assert board.json()["board_id"] == status.json()["board_id"]
        assert status.json()["board_id"] == str(stored.board_id)
    for user, settings_id in ((STRANGER, context.row.id), (OWNER, public.row.id)):
        reads = await _board_reads(client, path, settings_id, user)
        assert [r.status_code for r in reads] == [404, 404]


async def test_a_public_dataset_setup_board_reads_for_anyone(client, session, users):
    """A public dataset setup's board reads for any signed-in reader, as its
    leaderboard does, and carries no judge pairing."""
    _, public = await _setup(session, "public")
    stored = await stored_setup(session, public.row)
    board, status = await _board_reads(
        client, f"/datasets/{public.row.dataset_id}", public.row.id, STRANGER
    )
    assert board.status_code == status.status_code == 200, board.text
    assert status.json()["board_id"] == str(stored.board_id)
    assert status.json()["judge_board_id"] is None


async def test_a_personal_dataset_setup_board_reads_for_its_creator_alone(
    client, session, users
):
    """A personal dataset setup's board reads only for the reader who saved it."""
    creator, personal = await _setup(session, "custom")
    reads = await _board_reads(
        client, f"/datasets/{personal.row.dataset_id}", personal.row.id, OWNER
    )
    assert [r.status_code for r in reads] == [404, 404]
    mine = await read_dataset_stats(
        session,
        Principal(user_id=creator.user_id, role=creator.role),
        personal.row.dataset_id,
        None,
        None,
        personal.row.id,
    )
    stored = await stored_setup(session, personal.row)
    assert mine["board_id"] == str(stored.board_id)


async def test_an_analyze_read_names_exactly_one_board_source(client, session, users):
    """A read names a group or a model setup, never both and never neither."""
    _, context = await _setup(session, "benchmark")
    path = f"/custom-benchmarks/{context.row.custom_benchmark_id}/analyze"
    both = {"group_id": str(uuid4()), "settings_id": str(context.row.id)}
    for params in (both, {}):
        response = await client.get(path, params=params, headers=as_user(OWNER))
        assert response.status_code == 422, response.text


async def _model_board(session, rewards, names):
    """The stored board of a model setup on *rewards*' benchmark, one group per name."""
    benchmark, tasks, _ = await _scored(session, rewards)
    owner = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, owner)
    current = await groups.read_model_settings(session, context)
    window = {
        "model_provider": "openai",
        "reasoning_effort": "high",
        "task_version_from": 1,
        "task_version_to": 1,
        "harness_versions": {"codex": ["1.0.0"]},
    }
    context = await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=[t.task_id for t in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(), name=name, model_name=name, **window
                )
                for name in names
            ],
        ),
    )
    await drain_score_queue(session)
    stored = await stored_setup(session, context.row)
    return await analyze_parts.read_document(session, stored.board_id)


async def test_a_model_board_compares_every_group_with_attempts_on_shared_tasks(
    session, users
):
    """Model groups that each miss tasks still get the omnibus test and the task and
    metric fields, over the tasks every group with attempts ran; one without is out."""
    rewards = {**THREE, "model-c": (0.9, 0.1, None)}
    board = await _model_board(
        session, rewards, ("model-a", "model-b", "model-c", "model-z")
    )
    compared = {c["name"]: c["compared"] for c in board["configurations"]}
    assert compared == {
        "model-a": True,
        "model-b": True,
        "model-c": True,
        "model-z": False,
    }
    omnibus = board["stats"]["omnibus"]
    assert omnibus is not None
    assert (omnibus["configs"], omnibus["tasks"]) == (3, 2)
    reward_tasks = {r["task"] for r in board["task_field"] if r["key"] == "reward"}
    assert len(reward_tasks) == 2
    assert all(r["n"] == 3 for r in board["task_field"] if r["key"] == "reward")
    [field] = [r for r in board["metric_field"] if r["key"] == "reward"]
    assert field["n"] == 3


async def test_a_model_board_ranks_only_complete_groups_on_the_frontier_it_draws(
    session, users
):
    """A partial group shrinks the shared tasks to its own; the frontier still ranks the
    complete groups on the means the chart draws and never ranks the partial one."""
    # Equal cost per trial: partial model-c leads on its own mean (0.9), as Opus did on
    # 91 of RandomBench's 275 tasks; model-a beats model-b on all three, not on two.
    rewards = {
        "model-a": (0.4, 0.4, 0.9),
        "model-b": (0.6, 0.6, 0.1),
        "model-c": (0.9, 0.9, None),
    }
    board = await _model_board(session, rewards, tuple(rewards))
    name = {c["key"]: c["name"] for c in board["configurations"]}
    assert board["compared"]["tasks"] == 2
    rows = {name[f["config"]]: f for f in board["frontier"]}
    assert {n: r["cost_frontier"] for n, r in rows.items()} == {
        "model-a": True,
        "model-b": False,
        "model-c": False,
    }
    assert {n: r["complete"] for n, r in rows.items()} == {
        "model-a": True,
        "model-b": True,
        "model-c": False,
    }


async def test_a_failed_backfill_tries_again_on_its_own(session, users, monkeypatch):
    """No read marks a never-built setup, so a backfill that fails, as on a database
    restart, tries again after its wait and marks it."""
    _, context = await _setup(session, "benchmark")
    await session.execute(
        sa.delete(AnalyzeModelStats).where(
            AnalyzeModelStats.settings_id == context.row.id
        )
    )
    context.row.computed_at = None
    await session.flush()
    sessions, opened = worker_sessions(session), []

    def restarting():
        """The first session fails to open, as while the database restarts."""
        opened.append(1)
        if len(opened) == 1:
            raise ConnectionError("database restarting")
        return sessions()

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    assert await backfill_model_setups(restarting) == 0
    await background.drain_beside()
    await session.refresh(context.row)
    assert (len(opened), context.row.dirty) == (2, True)


async def test_a_start_up_projection_failing_early_still_backfills_setups(
    session, users, monkeypatch
):
    """A start-up step before the setup backfill fails, as on a database restart; the
    whole projection runs again after its wait and marks the never-built setup."""
    _, context = await _setup(session, "benchmark")
    await session.execute(
        sa.delete(AnalyzeModelStats).where(
            AnalyzeModelStats.settings_id == context.row.id
        )
    )
    context.row.computed_at = None
    await session.flush()
    real, calls = score_projection.backfill_stored_inputs, []

    async def restarting(sessions):
        """The first backfill fails, as while the database restarts."""
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database restarting")
        return await real(sessions)

    monkeypatch.setattr(score_projection, "backfill_stored_inputs", restarting)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    with pytest.raises(ConnectionError):
        await score_projection.project_queued(worker_sessions(session))
    await background.drain_beside()
    await session.refresh(context.row)
    assert (len(calls), context.row.dirty) == (2, True)
