"""Group reads and stored rows once a slot regrade graded a newer task version:
what they cost, name and withhold."""

from __future__ import annotations

import json
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    FINISHED,
    OWNER,
    READ_SHARE,
    STRANGER,
    _trial,
)
from custom_benchmark_rounds_api_support import (
    _benchmark as _custom_benchmark,
)
from custom_benchmark_rounds_api_support import (
    _group as _custom_group,
)
from group_void_rerun_support import (
    _shared_job,
)
from run_group_summary_support import (
    _row,
)
from run_groups_api_support import USER, _benchmark, _request
from test_run_groups_api_regrade import _next_version

from ge_api.db.tables import (
    Job,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Task,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services import run_group_summaries as summaries
from ge_api.services.run_group_retries import list_run_group_attempt_execution_history
from ge_api.services.run_groups import (
    RunGroupNotFound,
    _run_group_reads,
    read_run_group,
)
from ge_api.services.sync_reads import GroupListSelection, readable_group_lists
from ge_api.testing import (
    as_user,
    drain_group_asks,
    statement_log,
)
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def _seat_regrade(
    session,
    group: RunGroup,
    slot: RunGroupAttemptSlot,
    ran: UUID,
    newer: Task,
    *,
    submitted_by: str = OWNER,
) -> None:
    """A scored grading of job *ran*'s output on *newer*, made *slot*'s current
    execution as a slot regrade seats it."""
    regrade, _graded = await _trial(
        session,
        group,
        newer,
        member=False,
        submitted_by=submitted_by,
        finished_at=FINISHED + timedelta(hours=1),
    )
    regrade.source_agent_job_id = ran
    evals = {"nop": {"metrics": [{"mean": 1.0}], "pass_at_k": {}}}
    await session.execute(
        sa.update(Job)
        .where(Job.job_id == regrade.job_id)
        .values(harbor_payload={"stats": {"evals": evals}})
    )
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot.slot_id,
            group_id=group.group_id,
            task_id=slot.task_id,
            attempt_number=1,
            job_id=regrade.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=ran,
        )
    )
    await session.flush()
    current = await session.get(RunGroupAttemptCurrentExecution, slot.slot_id)
    current.attempt_number, current.job_id = 1, regrade.job_id
    await session.flush()


async def _slots_graded_on_newer_versions(
    session,
    seed: str,
    *,
    count: int = 1,
    submitted_by: str = OWNER,
    regrade_submitted_by: str = OWNER,
    moved: bool = True,
) -> tuple[RunGroup, list[Task], list[Task]]:
    """A shared private benchmark's slots, each graded on the version that replaced its
    member unless not *moved*: the group, the slots' tasks and the newer ones."""
    benchmark, sources = await _custom_benchmark(session, count=count)
    for source in sources:
        source.visibility = TaskVisibility.PRIVATE
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=False,
        )
    )
    group = await _custom_group(session, benchmark, sources, submitted_by=submitted_by)
    newers = []
    for index, source in enumerate(sources):
        ran, _trials, _voids, [slot] = await _shared_job(
            session, group, source, rewards=(0.5,), voids=0
        )
        if moved:
            newers.append(await _next_version(session, source, f"{seed}-{index}"))
            await _seat_regrade(
                session,
                group,
                slot,
                ran.job_id,
                newers[-1],
                submitted_by=regrade_submitted_by,
            )
    return group, sources, newers


@pytest.mark.parametrize("size", [1, 3])
@pytest.mark.parametrize(
    "source, stored, read",
    [("dataset", 11, 15), ("custom", 12, 16), ("custom, moved", 13, 17)],
)
async def test_a_group_read_checks_a_moved_slots_version_in_one_more_statement(
    client, session, users, source: str, stored: int, read: int, size: int
) -> None:
    """A custom group whose job ran another version than its slot's costs one statement
    more, stored or read; a batch of three costs what one costs."""
    groups, reader = [], OWNER
    if source == "dataset":
        reader = USER
        dataset_id, tasks = await _benchmark(session, count=1)
    for index in range(size):
        if source == "dataset":
            created = await client.post(
                "/run-groups",
                json=_request(dataset_id, tasks, key=f"cost-{index}"),
                headers=as_user(USER),
            )
            assert created.status_code == 202, created.text
            group_id = UUID(created.json()["group_id"])
            groups.append(await session.get(RunGroup, group_id))
        else:
            group, _sources, _newers = await _slots_graded_on_newer_versions(
                session, f"cost-{index}", moved=source == "custom, moved"
            )
            groups.append(group)
    await session.flush()
    counts = []
    for principal in (None, Principal(user_id=reader, role=Role.CONTRIBUTOR)):
        with statement_log(session) as statements:
            await _run_group_reads(session, tuple(groups), principal=principal)
        counts.append(sum("SAVEPOINT" not in sql for sql in statements))

    assert counts == [stored, read]


async def test_a_slot_regrade_on_a_member_version_keeps_the_shared_row(
    session, users
) -> None:
    """The share's audience reads the private member that replaced a slot's version."""
    group, _sources, [newer] = await _slots_graded_on_newer_versions(session, "member")

    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    [child] = row.detail["children"]
    assert (row.trial_data_visible, child["current_job_task_id"]) == (
        True,
        str(newer.task_id),
    )


async def test_a_shared_row_names_only_the_versions_its_audience_can_view(
    session, users
) -> None:
    """An owner-only row, never withheld, drops a version its benchmark moved past."""
    group, _sources, [held, moved] = await _slots_graded_on_newer_versions(
        session, "beside", count=2
    )
    group.owner_only = True
    await _next_version(session, moved, "beside-moved-on")

    await drain_group_asks(session)

    row = await _row(session, group.group_id)
    named = [child["current_job_task_id"] for child in row.detail["children"]]
    assert (row.trial_data_visible, named) == (True, [str(held.task_id), None])


async def test_a_dataset_row_still_names_a_regrades_newer_version(
    client, session, users
) -> None:
    """A dataset row's audience is an operator: a private newer version stays named."""
    dataset_id, [task] = await _benchmark(session, count=1)
    request = _request(dataset_id, [task], key="dataset-newer")
    request["run"] = {**request["run"], "n_attempts": 1}
    created = await client.post("/run-groups", json=request, headers=as_user(USER))
    assert created.status_code == 202, created.text
    group_id = UUID(created.json()["group_id"])
    job_id = UUID(created.json()["children"][0]["job_id"])
    group = await session.get(RunGroup, group_id)
    slot = await session.scalar(
        sa.select(RunGroupAttemptSlot).where(RunGroupAttemptSlot.group_id == group_id)
    )
    newer = await _next_version(session, task, "dataset-newer-version")
    newer.visibility = TaskVisibility.PRIVATE
    await _seat_regrade(session, group, slot, job_id, newer)

    await drain_group_asks(session)

    row = await _row(session, group_id)
    [child] = row.detail["children"]
    assert (row.trial_data_visible, child["current_job_task_id"]) == (
        True,
        str(newer.task_id),
    )


async def test_a_viewer_outside_the_benchmark_gets_no_stored_row(
    session, users
) -> None:
    """The stored row naming a newer version reaches the benchmark's audience alone."""
    group, _sources, [newer] = await _slots_graded_on_newer_versions(session, "outside")
    await drain_group_asks(session)
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    outsider = Principal(user_id=READ_SHARE, role=Role.CONTRIBUTOR)
    source = GroupListSelection(custom_benchmark_id=group.custom_benchmark_id)

    granted = await summaries.read_stored_run_group(session, group.group_id, grantee)
    with pytest.raises(RunGroupNotFound):
        await summaries.read_stored_run_group(session, group.group_id, outsider)
    listed = await summaries.list_run_groups(
        session,
        outsider,
        dataset_id=None,
        custom_benchmark_id=group.custom_benchmark_id,
        limit=10,
        offset=0,
    )
    synced = await readable_group_lists(session, outsider, [source])

    assert granted.children[0].current_job_task_id == newer.task_id
    assert (listed, synced) == (([], 0), [])


async def test_a_reader_who_cannot_view_a_regrades_version_gets_no_task_id(
    session, users
) -> None:
    """A submitter whose view of the newer version ends keeps the run, not that id."""
    group, [source], [newer] = await _slots_graded_on_newer_versions(
        session, "left", submitted_by=STRANGER, regrade_submitted_by=STRANGER
    )
    submitter = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    async def told(reader: Principal) -> tuple[UUID | None, list[UUID | None]]:
        """The version ids the group read and the lineage give *reader*."""
        read = await read_run_group(session, group.group_id, reader)
        history, _total, _cursor = await list_run_group_attempt_execution_history(
            session, group.group_id, reader, limit=10, cursor=None
        )
        return read.children[0].current_job_task_id, [
            execution.job_task_id for execution in history
        ]

    while_member = await told(submitter)
    await _next_version(session, newer, "moved-on")
    after_it_left = await told(submitter)
    to_its_author = await told(owner)

    seen = (newer.task_id, [source.task_id, newer.task_id])
    assert (while_member, after_it_left, to_its_author) == (
        seen,
        (None, [source.task_id, None]),
        seen,
    )


async def test_a_grantee_gets_nothing_of_a_regrade_on_an_unapproved_version(
    session, users
) -> None:
    """An unapproved newer member's id and results stay from the share's readers."""
    group, _sources, [newer] = await _slots_graded_on_newer_versions(
        session, "unapproved"
    )
    newer.generated_origin = GENERATED_ORIGIN_UNAPPROVED
    await drain_group_asks(session)
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)
    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)

    full = await read_run_group(session, group.group_id, owner)
    detail = await read_run_group(session, group.group_id, grantee)
    summary = await summaries.read_stored_run_group(session, group.group_id, grantee)
    history = await list_run_group_attempt_execution_history(
        session, group.group_id, grantee, limit=10, cursor=None
    )
    row = await _row(session, group.group_id)

    assert full.children[0].current_job_task_id == newer.task_id
    assert full.children[0].outcomes is not None and full.harbor_aggregates
    for read in (detail, summary):
        [child] = read.children
        assert (
            read.trial_data_visible,
            child.current_job_task_id,
            child.outcomes,
            read.harbor_aggregates,
        ) == (False, None, None, [])
    assert history == ((), None, None)
    assert str(newer.task_id) not in json.dumps([row.summary, row.detail])


async def test_a_grantee_gets_nothing_once_a_regrades_version_leaves_the_benchmark(
    session, users
) -> None:
    """The lineage and group read keep a departed version's results from a grantee."""
    group, _sources, [newer] = await _slots_graded_on_newer_versions(
        session, "departed"
    )
    grantee = Principal(user_id=STRANGER, role=Role.CONTRIBUTOR)

    async def history() -> tuple[tuple, int, object]:
        """The grantee's page of the execution lineage."""
        return await list_run_group_attempt_execution_history(
            session, group.group_id, grantee, limit=10, cursor=None
        )

    _executions, while_member, _cursor = await history()
    await _next_version(session, newer, "departed-on")
    read = await read_run_group(session, group.group_id, grantee)
    after = await history()

    [child] = read.children
    assert while_member == 2
    assert (read.trial_data_visible, child.status, child.outcomes, after) == (
        False,
        None,
        None,
        ((), None, None),
    )
