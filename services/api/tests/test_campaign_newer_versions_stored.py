"""A campaign group's stored row carries the newer task versions its submitter could
run, so the campaign page draws its banner from Zero with no retry-state read."""

from __future__ import annotations

from datetime import UTC, datetime
from itertools import product
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_group_summary_support import _asked
from run_groups_api_support import USER
from test_campaigns_api import ADMIN, _cells, _other_run, _range
from test_campaigns_custom_api import (
    _community,
    _fail_and_return,
    _newer_ids,
    _push_fix,
    _start,
    _use_latest,
)
from test_group_void_rerun import _api_trial
from test_round_completion_api import OTHER
from test_run_group_summaries import _launched, _set_state

from ge_api.db.tables import (
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmarkTask,
    Job,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupSummary,
    RunGroupSummaryAsk,
    RunGroupTask,
    Task,
)
from ge_api.services import owned_run_deletion
from ge_api.services import run_group_summaries as summaries
from ge_api.services.custom_benchmarks import set_member_order
from ge_api.services.run_group_retries import schedule_automatic_run_group_retries
from ge_api.testing import as_user, drain_group_asks
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

FIELD = "newer_version_task_ids"


async def _summary(session, group_id: UUID) -> dict:
    """The group's stored summary after every waiting ask is answered."""
    await drain_group_asks(session)
    row = await session.get(RunGroupSummary, group_id, populate_existing=True)
    assert row is not None
    return row.summary


async def _failed_with_a_fix(client, session, fake_catalogs, tmp_path):
    """A Community campaign whose starter's run failed and was given back, then the
    first task's fix pushed, which moves its open tile to the fix."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    await _fail_and_return(session, group_id)
    pushed = await _push_fix(client, session, tmp_path, tasks[0])
    return started, group_id, run, tasks, pushed


def _finalized_copy(source: RunGroup, key: str) -> RunGroup:
    """A group as `finalize_run_group` inserts a rerun of *source*: its columns and a
    launch record that does not name the source yet; the route's update adds that."""
    return RunGroup(
        **{
            column.key: getattr(source, column.key)
            for column in sa.inspect(RunGroup).column_attrs
            if column.key
            not in {"group_id", "created_at", "idempotency_key", "launch_request"}
        },
        group_id=uuid4(),
        idempotency_key=f"{key}-{uuid4()}",
        launch_request={
            name: value
            for name, value in (source.launch_request or {}).items()
            if name != "rerun_of"
        },
    )


async def _refresh_statements(session, group_id: UUID) -> int:
    """How many statements one pass over *group_id* sends."""
    await session.flush()
    connection = (await session.connection()).sync_connection
    sent = 0

    def tally(*_args) -> None:
        """Count one statement."""
        nonlocal sent
        sent += 1

    sa.event.listen(connection, "before_cursor_execute", tally)
    try:
        assert await summaries.refresh_group(session, group_id)
    finally:
        sa.event.remove(connection, "before_cursor_execute", tally)
    return sent


async def test_a_campaign_groups_failed_task_with_a_newer_version_is_stored(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """The stored list is what the retry-state route answers the submitter."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )

    stored = (await _summary(session, group_id)).get(FIELD)

    assert stored == [str(pushed)]
    assert stored == await _newer_ids(client, started["group_id"])


async def test_a_group_off_a_campaign_carries_no_field(client, session, users) -> None:
    """A failed group launched on its own never stores the list."""
    group_id, job_id = await _launched(client, session, "off-campaign")
    job = await session.get(JobSubmission, job_id)
    assert job is not None
    _set_state(job, RunStatus.FAILED)

    assert FIELD not in await _summary(session, group_id)


async def test_a_campaign_group_with_nothing_failed_stores_an_empty_list(
    client, session, users, fake_catalogs
) -> None:
    """With no settled failed or void slot the list is empty, and stored as such."""
    benchmark_id, run, _tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)

    assert (await _summary(session, UUID(started["group_id"]))).get(FIELD) == []


async def test_a_withheld_campaign_group_stores_no_newer_version_ids(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Private campaign trial outcomes do not leave newer task ids in the shared row."""
    _started, group_id, _run, task_ids, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    task = await session.get(Task, task_ids[0])
    job = await session.scalar(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptExecution,
            RunGroupAttemptExecution.job_id == JobSubmission.job_id,
        )
        .where(
            RunGroupAttemptExecution.group_id == group_id,
            RunGroupAttemptExecution.task_id == task_ids[0],
        )
    )
    assert task is not None and job is not None
    session.add(
        Job(
            job_id=job.job_id,
            n_total_trials=1,
            n_completed_trials=1,
            harbor_payload={},
        )
    )
    trial = _api_trial(job.job_id, task, 1, void=False)
    trial.owner_only = True
    session.add(trial)
    await session.flush()
    stored = await _summary(session, group_id)

    assert FIELD not in stored


async def test_a_group_whose_first_slot_fails_later_gets_its_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A group stores its list from launch, empty before its first failure; the
    failure and a later fix then fill it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    group_id = UUID(started["group_id"])
    assert (await _summary(session, group_id)).get(FIELD) == []

    await _fail_and_return(session, group_id)
    assert (await _summary(session, group_id))[FIELD] == []
    pushed = await _push_fix(client, session, tmp_path, tasks[0])

    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    assert [str(pushed)] == await _newer_ids(client, started["group_id"])


async def test_another_contributor_taking_the_tile_empties_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A tile leaving `open` asks the campaign's groups that store the list."""
    started, group_id, run, _tasks, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]

    taken = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 0, "take"),
        headers=as_user(OTHER),
    )

    assert taken.status_code == 202, taken.text
    assert (await _summary(session, group_id))[FIELD] == []


async def test_ending_the_campaign_empties_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Ending cancels the campaign's groups, and that cancel asks: a campaign leaves a
    live status with no ask of its own (see the migration's `ROW_ASKS` note)."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]

    ended = await client.post(
        f"/campaigns/{started['campaign_id']}/end", headers=as_user(ADMIN)
    )

    assert ended.status_code == 204, ended.text
    assert (await _summary(session, group_id))[FIELD] == []


async def test_a_membership_move_changes_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A benchmark's member moving between versions asks the groups that store the
    list: moved back to the version that failed, the task has no newer version."""
    _started, group_id, _run, tasks, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    old = await session.get(Task, tasks[0])
    assert old is not None

    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == pushed)
        .values(task_id=old.task_id, task_digest=old.digest)
    )

    assert (await _summary(session, group_id))[FIELD] == []


async def _without_the_key(session, group_id: UUID) -> None:
    """Answer every ask, then drop the list from the stored row, as a row written before
    `CALCULATION_VERSION` 4 holds it."""
    await drain_group_asks(session)
    await session.execute(
        sa.update(RunGroupSummary)
        .where(RunGroupSummary.group_id == group_id)
        .values(summary=RunGroupSummary.summary.op("-")(FIELD))
    )
    row = await session.get(RunGroupSummary, group_id, populate_existing=True)
    assert row is not None and FIELD not in row.summary
    assert await _asked(session, group_id) == 0


async def test_a_campaign_group_whose_row_lacks_the_key_is_still_asked(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A row with no list yet (the first pass after the deploy) is asked by a tile, a
    member and a rerun write, so a write landing before that pass is not missed."""
    started, group_id, run, tasks, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )

    await _without_the_key(session, group_id)
    taken = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 0, "take"),
        headers=as_user(OTHER),
    )
    assert taken.status_code == 202, taken.text
    assert await _asked(session, group_id) > 0

    await _without_the_key(session, group_id)
    old = await session.get(Task, tasks[0])
    assert old is not None
    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == pushed)
        .values(task_id=old.task_id, task_digest=old.digest)
    )
    assert await _asked(session, group_id) > 0

    await _without_the_key(session, group_id)
    source = await session.get(RunGroup, group_id)
    assert source is not None
    rerun = _finalized_copy(source, "keyless")
    session.add(rerun)
    await session.flush()
    assert rerun.launch_request is not None
    rerun.launch_request = {**rerun.launch_request, "rerun_of": str(group_id)}
    assert await _asked(session, group_id) > 0


async def test_one_statement_claiming_many_tiles_asks_each_group_once(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A join claims its range in one UPDATE, and that statement asks each of the
    campaign's groups once, however many tiles it moved."""
    started, group_id, *_rest = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    await drain_group_asks(session)
    tiles = [
        c for c in await _cells(session, started["campaign_id"]) if c.state == "open"
    ]
    assert len(tiles) > 1

    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.state == "open",
        )
        .values(state="claimed", contributor_user_id=USER, claimed_at=sa.func.now())
    )

    assert await _asked(session, group_id) == 1


async def test_moving_an_open_tile_to_another_task_asks_the_campaigns_groups(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """`follow_new_versions` moves a tile by rewriting its key, so its old and new rows
    pair on nothing, and the move still asks the campaign's groups."""
    started, group_id, _run, tasks, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    await drain_group_asks(session)

    await session.execute(
        sa.update(CampaignTask)
        .where(
            CampaignTask.campaign_id == UUID(started["campaign_id"]),
            CampaignTask.task_id == pushed,
            CampaignTask.state == "open",
        )
        .values(task_id=tasks[0])
    )

    assert await _asked(session, group_id) == 1


async def test_one_statement_moving_many_members_asks_each_group_once(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Members moved between versions in one UPDATE ask each campaign group of the
    benchmark once, as the tile asks do."""
    _started, group_id, _run, tasks, first = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    second = await _push_fix(client, session, tmp_path, tasks[1])
    olds = {
        pushed: await session.get(Task, task_id)
        for pushed, task_id in ((first, tasks[0]), (second, tasks[1]))
    }
    await drain_group_asks(session)

    await session.execute(
        sa.update(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id.in_(olds))
        .values(
            task_id=sa.case(
                {
                    pushed: sa.literal(old.task_id, sa.Uuid)
                    for pushed, old in olds.items()
                },
                value=CustomBenchmarkTask.task_id,
            ),
            task_digest=sa.case(
                {pushed: old.digest for pushed, old in olds.items()},
                value=CustomBenchmarkTask.task_id,
            ),
        )
    )

    assert await _asked(session, group_id) == 1


async def test_reordering_the_members_asks_the_groups_and_reorders_the_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """The stored list follows member order, and a reorder rewrites only `ordinal`, so
    that write asks the benchmark's groups and the next pass stores the new order."""
    started, group_id, _run, tasks, first = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    second = await _push_fix(client, session, tmp_path, tasks[1])
    assert (await _summary(session, group_id))[FIELD] == [str(first), str(second)]
    group = await session.get(RunGroup, group_id)
    assert group is not None and group.custom_benchmark_id is not None
    members = list(
        await session.scalars(
            sa.select(CustomBenchmarkTask.task_id)
            .where(CustomBenchmarkTask.benchmark_id == group.custom_benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal)
        )
    )
    assert members[:2] == [first, second]

    await set_member_order(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        group.custom_benchmark_id,
        [second, first, *members[2:]],
        members,
    )

    assert await _asked(session, group_id) == 1
    assert (await _summary(session, group_id))[FIELD] == [str(second), str(first)]
    assert [str(second), str(first)] == await _newer_ids(client, started["group_id"])


async def test_the_asks_reach_exactly_the_groups_that_store_the_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Over every mix of campaign, custom benchmark and comparison, a write naming the
    group asks for it exactly when `_newer_versions` computes a list for it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    community = await session.get(RunGroup, UUID(started["group_id"]))
    assert community is not None
    dataset_id = await session.scalar(
        sa.select(CanonicalDatasetTask.dataset_id).where(
            CanonicalDatasetTask.task_id == tasks[0]
        )
    )
    asked, gated = {}, {}

    for mix in product((True, False), repeat=3):
        on_campaign, on_benchmark, compared = mix
        group = _finalized_copy(community, "mix")
        if not on_benchmark:
            group.custom_benchmark_id = group.benchmark_snapshot_digest = None
            group.dataset_id = dataset_id
        group.campaign_id = community.campaign_id if on_campaign else None
        group.comparison_id = uuid4() if compared else None
        session.add(group)
        await session.flush()
        await session.execute(
            sa.delete(RunGroupSummaryAsk).where(
                RunGroupSummaryAsk.group_id == group.group_id
            )
        )
        naming = _finalized_copy(community, "names")
        assert naming.launch_request is not None
        naming.launch_request = {
            **naming.launch_request,
            "rerun_of": str(group.group_id),
        }
        session.add(naming)

        asked[mix] = await _asked(session, group.group_id) > 0
        gated[mix] = await summaries._newer_versions(session, group) is not None

    assert any(gated.values())
    assert asked == gated


async def test_a_rerun_launched_without_a_tile_claim_empties_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A rerun holding the newer version asks its source even when no tile moves: the
    rerun flushes as `finalize_run_group` writes it, then the route names its source."""
    _started, group_id, _run, _tasks, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    source = await session.get(RunGroup, group_id)
    [member] = (
        await session.scalars(
            sa.select(RunGroupTask).where(RunGroupTask.group_id == group_id).limit(1)
        )
    ).all()
    fix = await session.get(Task, pushed)
    assert source is not None and fix is not None
    rerun = _finalized_copy(source, "rerun")
    session.add(rerun)
    session.add(
        RunGroupTask(
            group_id=rerun.group_id,
            ordinal=0,
            task_id=fix.task_id,
            task_digest=fix.digest,
            archive_digest=member.archive_digest,
        )
    )
    assert await _asked(session, group_id) == 0

    assert rerun.launch_request is not None
    rerun.launch_request = {**rerun.launch_request, "rerun_of": str(group_id)}

    assert await _asked(session, group_id) == 1
    assert (await _summary(session, group_id))[FIELD] == []
    # As `task_qa_proposals` adds its proposal id: the named source does not move.
    rerun.launch_request = {**rerun.launch_request, "qa_proposal_id": str(uuid4())}
    assert await _asked(session, group_id) == 0


async def _rerun_of_two_sources(client, session, fake_catalogs, tmp_path):
    """A rerun naming one of two stored Community sources, with every ask answered:
    the rerun, the source it names and the other source."""
    _started, group_id, *_rest = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    source = await session.get(RunGroup, group_id)
    assert source is not None
    other, rerun = _finalized_copy(source, "other"), _finalized_copy(source, "moved")
    session.add_all([other, rerun])
    await session.flush()
    assert rerun.launch_request is not None
    rerun.launch_request = {**rerun.launch_request, "rerun_of": str(group_id)}
    assert FIELD in await _summary(session, other.group_id)
    return rerun, group_id, other.group_id


async def test_moving_rerun_of_asks_the_source_it_left_and_the_one_it_names(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A rerun's tasks leave the list of the source it named before and join the new
    one's, so both stored lists move."""
    rerun, named, other = await _rerun_of_two_sources(
        client, session, fake_catalogs, tmp_path
    )

    rerun.launch_request = {**rerun.launch_request, "rerun_of": str(other)}

    assert (await _asked(session, named), await _asked(session, other)) == (1, 1)


async def test_clearing_rerun_of_asks_the_source_it_named(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A rerun that no longer names its source gives its tasks back to that list."""
    rerun, named, other = await _rerun_of_two_sources(
        client, session, fake_catalogs, tmp_path
    )

    rerun.launch_request = {
        name: value
        for name, value in rerun.launch_request.items()
        if name != "rerun_of"
    }

    assert (await _asked(session, named), await _asked(session, other)) == (1, 0)


async def test_a_retry_decision_with_no_replacement_fills_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A failed slot waiting on an automatic retry is left out of the list; the
    scheduler ends that wait by writing only its decision, so that write asks."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    # A failed execution the scheduler has not decided on, as a failed retry leaves it.
    await session.execute(
        sa.update(RunGroupAttemptExecution)
        .where(RunGroupAttemptExecution.group_id == group_id)
        .values(automatic_retry_decision=None, automatic_retry_evaluated_at=None)
    )
    await session.execute(
        sa.update(RunGroup)
        .where(RunGroup.group_id == group_id)
        .values(retry_max_retries=0)
    )
    session.add(RunGroupSummaryAsk(group_id=group_id))
    assert (await _summary(session, group_id))[FIELD] == []

    settled = await schedule_automatic_run_group_retries(
        session, now=datetime.now(UTC), limit=10
    )

    assert settled.evaluated and not settled.created
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    assert [str(pushed)] == await _newer_ids(client, started["group_id"])


async def test_a_task_with_one_slot_failed_and_one_queued_stores_its_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A child's status reads queued over a failed slot, so no count shows the failure;
    the list is still stored, as retry state names it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, {**run, "n_attempts": 2}, last=0)
    group_id = UUID(started["group_id"])
    await _fail_and_return(session, group_id)
    retried = await client.post(
        f"/run-groups/{group_id}/retry",
        json={"idempotency_key": "both-slots", "max_replacements": 4},
        headers=as_user(USER),
    )
    assert retried.status_code == 202, retried.text
    assert retried.json()["created_count"] == 2
    first = await session.scalar(
        sa.select(JobSubmission)
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.job_id == JobSubmission.job_id,
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        )
        .where(RunGroupAttemptSlot.group_id == group_id)
        .order_by(RunGroupAttemptSlot.sample_ordinal)
        .limit(1)
    )
    assert first is not None
    first.status = first.terminal_status = RunStatus.FAILED
    first.failure_stage, first.failure_reason = "agent", "agent_error"
    first.failure_retryable = False
    pushed = await _push_fix(client, session, tmp_path, tasks[0])

    stored = await _summary(session, group_id)

    assert (stored["progress"]["failed_count"], stored["attempts"]["failed_count"]) == (
        0,
        0,
    )
    assert stored.get(FIELD) == [str(pushed)]
    assert stored[FIELD] == await _newer_ids(client, started["group_id"])


async def test_a_rerun_of_that_names_no_group_still_writes(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """The rerun ask matches only the uuid text a rerun writes, so a `rerun_of` that
    is no uuid asks nothing and the route's update goes through."""
    _started, group_id, *_rest = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    source = await session.get(RunGroup, group_id)
    assert source is not None
    copy = _finalized_copy(source, "odd")
    session.add(copy)
    await session.flush()
    await drain_group_asks(session)

    assert copy.launch_request is not None
    copy.launch_request = {**copy.launch_request, "rerun_of": "not-a-uuid"}

    assert await _asked(session, group_id) == 0
    stored = await session.scalar(
        sa.select(RunGroup.launch_request["rerun_of"].astext).where(
            RunGroup.group_id == copy.group_id
        )
    )
    assert stored == "not-a-uuid"


async def test_use_latest_version_empties_the_stored_list(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """The rerun claims the moved tile in its own commit, which asks the source."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]

    rerun = await _use_latest(client, started["group_id"], "latest")

    assert rerun.status_code == 202, rerun.text
    [tile] = [
        c for c in await _cells(session, started["campaign_id"]) if c.ordinal == 0
    ]
    assert tile.state == "claimed"
    assert (await _summary(session, group_id))[FIELD] == []


async def test_the_list_costs_a_quiet_campaign_group_its_selection_only(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """A campaign group with nothing failed sends `QUIET_STATEMENTS` for the list; one
    with a failure sends at most `ADDED_STATEMENTS` more than a pass without it."""
    started, group_id, run, *_rest = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "quiet"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    quiet = UUID(joined.json()["group_id"])
    await drain_group_asks(session)
    with_list = await _refresh_statements(session, group_id)
    quiet_with = await _refresh_statements(session, quiet)
    print(  # noqa: T201 -- the numbers the PR body reports
        f"refresh statements: failed group {with_list}, quiet group {quiet_with}"
    )

    async def none(*_args) -> None:
        """No list, as before this field."""

    monkeypatch.setattr(summaries, "_newer_versions", none)
    await _refresh_statements(session, group_id)  # drops the key: one more write
    await _refresh_statements(session, quiet)
    without_list = await _refresh_statements(session, group_id)
    quiet_without = await _refresh_statements(session, quiet)

    print(  # noqa: T201 -- the numbers the PR body reports
        f"without the list: failed group {without_list}, quiet group {quiet_without}"
    )
    assert quiet_with - quiet_without == QUIET_STATEMENTS
    assert with_list - without_list <= ADDED_STATEMENTS


async def test_purging_failed_campaign_job_withholds_stored_list_keeps_retry(
    client, session, users, fake_catalogs, tmp_path, monkeypatch
) -> None:
    """Purging a failed Community campaign job via owned deletion sets `purged_at`,
    flipping the stored row to `trial_data_visible=False` and dropping
    `newer_version_task_ids` for the owner while `GET /run-groups/{id}/retry-state`
    still returns it."""
    started, group_id, *_rest, pushed = await _failed_with_a_fix(
        client, session, fake_catalogs, tmp_path
    )
    assert (await _summary(session, group_id))[FIELD] == [str(pushed)]
    job_id = await session.scalar(
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.group_id == group_id
        )
    )
    assert job_id is not None

    async def no_outputs(*_args, **_kwargs) -> int:
        """Keep external deletion hermetic while executing DB deletion."""
        return 0

    monkeypatch.setattr(owned_run_deletion, "_purge_bucket", no_outputs)
    monkeypatch.setattr(owned_run_deletion, "_purge_local", no_outputs)
    preview = await owned_run_deletion.preview_owned_deletion(session, USER, [job_id])
    deleted = await owned_run_deletion.delete_owned_runs(
        session,
        USER,
        preview["preview_token"],
        live_relay_store=no_outputs,
        data_root=tmp_path,
    )
    assert deleted["deleted_job_ids"] == [job_id]
    assert not deleted["failed_job_ids"]

    summary = await _summary(session, group_id)
    assert summary["trial_data_visible"] is False
    assert FIELD not in summary
    assert await _newer_ids(client, started["group_id"]) == [str(pushed)]


#: The list's statements in one pass over a failed campaign group, measured 2026-11-14
#: on this fixture (14 to 21); a group's pass runs at most once per `SPACING_SECONDS`.
ADDED_STATEMENTS = 7
#: The list's statements in one pass over a quiet campaign group: the void-pair read
#: and the failed-slot read.
QUIET_STATEMENTS = 2
