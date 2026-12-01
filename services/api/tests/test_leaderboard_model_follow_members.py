"""A model setup saved with every task follows its owner's members."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import OWNER, _benchmark, _digest
from dataset_reads_api_support import STRANGER
from leaderboard_model_consistency_support import _save
from test_leaderboard_model_membership import (
    _change_membership,
    _dataset,
    _member_values,
)

from ge_api.db.tables import CanonicalDatasetTask, CustomBenchmarkTask, Dataset, Task
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.custom_benchmarks import CustomBenchmarkConflict
from ge_api.services.leaderboard_model_refresh import setup_families
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


def _owner(benchmark) -> groups.ModelGroupOwner:
    """The benchmark's owner, who edits its model setup."""
    return groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )


async def _add_member(session, benchmark, ordinal: int) -> Task:
    """Pin a new task on the benchmark, as an append writes it."""
    task = Task(
        org=OWNER,
        name=f"t-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title=f"Task {ordinal}",
    )
    session.add(task)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=ordinal,
            task_id=task.task_id,
            task_digest=task.digest,
        )
    )
    await session.flush()
    return task


async def _families(session, owner) -> set[tuple[str, str]]:
    """The task families the saved setup's rows score now."""
    context = await groups.model_group_context(session, owner)
    return set(groups.setup_families(context))


def _keys(tasks) -> set[tuple[str, str]]:
    """Each task's `org/name` family."""
    return {(task.org, task.name) for task in tasks}


async def test_a_setup_holding_every_task_picks_up_a_new_member(session, users) -> None:
    """A member added after the save joins the setup, on the summary too."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    await _save(session, owner, tasks)

    added = await _add_member(session, benchmark, 2)

    assert await _families(session, owner) == _keys([*tasks, added])
    context = await groups.model_group_context(session, owner)
    assert added.task_id in groups.read_model_summary(context).task_ids


async def test_a_narrower_setup_keeps_the_tasks_it_saved(session, users) -> None:
    """A subset is a deliberate choice, so a new member stays out of it."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    await _save(session, owner, tasks[:1])

    await _add_member(session, benchmark, 2)

    assert await _families(session, owner) == _keys(tasks[:1])


async def test_saving_a_narrower_list_stops_following(session, users) -> None:
    """Unticking a task on a following setup fixes it to what remains."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    await _save(session, owner, tasks)
    await _save(session, owner, tasks[:1])

    await _add_member(session, benchmark, 2)

    assert await _families(session, owner) == _keys(tasks[:1])


async def test_a_member_that_leaves_a_following_setup_drops_out(session, users) -> None:
    """The setup reads the members as they are now, in both directions."""
    benchmark, tasks = await _benchmark(session, 3)
    owner = _owner(benchmark)
    await _save(session, owner, tasks)

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[2].task_id,
        )
    )

    assert await _families(session, owner) == _keys(tasks[:2])


async def test_a_draft_opened_before_a_new_member_cannot_stop_following(
    session, users
) -> None:
    """A stale editor's save is refused, so it cannot fix the list by omission."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    await _save(session, owner, tasks)
    context = await groups.model_group_context(session, owner)
    draft = await groups.read_model_settings(session, context)

    await _add_member(session, benchmark, 2)

    context = await groups.model_group_context(session, owner)
    with pytest.raises(CustomBenchmarkConflict):
        await groups.write_model_settings(
            session,
            context,
            groups.LeaderboardModelSettingsWrite(
                version=draft.version, task_ids=draft.task_ids, groups=draft.groups
            ),
        )
    assert context.row is not None
    assert context.row.definition["follows_members"] is True


async def test_a_draft_opened_before_a_member_left_cannot_start_following(
    session, users
) -> None:
    """A stale save of a fixed setup is refused, so it cannot become a follower."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    await _save(session, owner, tasks[:1])
    context = await groups.model_group_context(session, owner)
    draft = await groups.read_model_settings(session, context)

    await session.execute(
        sa.delete(CustomBenchmarkTask).where(
            CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id,
            CustomBenchmarkTask.task_id == tasks[1].task_id,
        )
    )

    context = await groups.model_group_context(session, owner)
    with pytest.raises(CustomBenchmarkConflict):
        await groups.write_model_settings(
            session,
            context,
            groups.LeaderboardModelSettingsWrite(
                version=draft.version, task_ids=draft.task_ids, groups=draft.groups
            ),
        )


async def test_an_editor_who_cannot_see_a_member_keeps_the_setup_following(
    session, users
) -> None:
    """A save holding every task on offer follows, whatever the editor cannot see."""
    benchmark, tasks = await _benchmark(session, 2)
    await _save(session, _owner(benchmark), tasks)
    hidden = await _add_member(session, benchmark, 2)
    hidden.visibility = TaskVisibility.PRIVATE
    for task in tasks:
        task.visibility = TaskVisibility.BENCHMARK
    await session.flush()
    editor = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await groups.model_group_context(session, editor)
    current = await groups.read_model_settings(session, context)

    context = await groups.write_model_settings(
        session,
        context,
        groups.LeaderboardModelSettingsWrite(
            version=current.version, task_ids=current.task_ids, groups=current.groups
        ),
    )

    assert context.row is not None
    assert context.row.definition.get("follows_members") is True


async def test_a_following_setup_is_refreshed_for_any_changed_family(
    session, users
) -> None:
    """A run on a new member must rebuild the setup, so it holds no fixed family set."""
    benchmark, tasks = await _benchmark(session, 2)
    owner = _owner(benchmark)
    following = await _save(session, owner, tasks)
    assert following.row is not None
    assert setup_families(following.row.definition) is None

    other, chosen = await _benchmark(session, 2)
    fixed = await _save(session, _owner(other), chosen[:1])
    assert fixed.row is not None
    assert setup_families(fixed.row.definition) == _keys(chosen[:1])


async def test_a_reader_who_cannot_see_a_new_member_keeps_the_saved_tasks(
    session, users
) -> None:
    """A new member the reader may not see joins for others but not for them."""
    benchmark, tasks = await _benchmark(session, 2)
    await _save(session, _owner(benchmark), tasks)
    hidden = await _add_member(session, benchmark, 2)
    hidden.visibility = TaskVisibility.PRIVATE
    await session.flush()
    stranger = groups.ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    for task in tasks:
        task.visibility = TaskVisibility.BENCHMARK
    await session.flush()

    assert await _families(session, stranger) == _keys(tasks)
    assert await _families(session, _owner(benchmark)) == _keys([*tasks, hidden])


async def test_a_library_setup_stays_on_the_tasks_it_saved(session, users) -> None:
    """A dataset never follows, even when its save held every task on offer."""
    dataset, tasks = await _dataset(session, 2)
    member = await _member_values(session, dataset, 1)
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(
            CanonicalDatasetTask.dataset_id == dataset,
            CanonicalDatasetTask.ordinal == 1,
        )
    )
    await session.execute(
        sa.update(Dataset).where(Dataset.dataset_id == dataset).values(task_count=1)
    )
    owner = groups.ModelGroupOwner(
        dataset, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), kind="custom"
    )
    context = await _save(session, owner, tasks[:1])
    assert context.row is not None
    assert "follows_members" not in context.row.definition

    await _change_membership(session, "insert", member, None)

    assert await _families(session, owner) == _keys(tasks[:1])
