"""Run again: a finished run group's stored launch over its source's tasks now."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    Campaign,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupTask,
    Task,
    Trial,
)
from ge_api.schemas import (
    RUN_GROUP_SUBSET_LIMIT,
    CampaignJoinRequest,
    RunGroupAllSelection,
    RunGroupComparisonSubmitRequest,
    RunGroupLaunchRequest,
    RunGroupRerunScope,
    RunGroupSubmitRequest,
    RunGroupSubsetSelection,
)
from ge_api.services.campaigns import campaign_launch_key, held_claims
from ge_api.services.custom_benchmarks import member_rows_query, newest_by_name
from ge_api.services.run_group_retries import (
    awaiting_automatic_retry,
    newer_version_task_ids,
    stored_launch_runs,
)
from ge_api.services.run_groups import (
    RunGroupNotFound,
    RunGroupRefused,
    can_read_run_group,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

_FINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}


@dataclass(frozen=True)
class ComparisonRerun:
    """A rerun of a comparison sibling: every sibling again, which one was asked, and
    the comparison it reruns."""

    request: RunGroupComparisonSubmitRequest
    position: int
    rerun_of: UUID


@dataclass(frozen=True)
class CampaignRejoin:
    """Use latest version of a campaign's run: a join of its campaign that claims only
    the open tiles of the moved tasks, launched as the run's rerun."""

    campaign_id: UUID
    request: CampaignJoinRequest
    only: frozenset[UUID]


@dataclass(frozen=True)
class RerunReplay:
    """The group an earlier request under the same key already started."""

    group_id: UUID


async def rerun_request(
    session: AsyncSession,
    group_id: UUID,
    principal: Principal,
    idempotency_key: str,
    scope: RunGroupRerunScope = "all",
) -> RunGroupSubmitRequest | ComparisonRerun | CampaignRejoin | RerunReplay:
    """*group_id*'s launch again over its source's tasks now (a custom benchmark's
    current version of each), or over only its failed tasks that moved to newer ones."""
    group = await session.get(RunGroup, group_id)
    if not can_read_run_group(group, principal):
        raise RunGroupNotFound(f"no run group {group_id}")
    newer = scope == "newer_versions"
    if newer and group.comparison_id is not None:
        raise RunGroupRefused(
            "a compared run moves to newer versions with its siblings; use Run again"
        )
    source = group.comparison_id or group.group_id
    # Every rerun of a source waits here for an earlier one's commit, so Use latest sees
    # any newer task that rerun took as held; two Run again presses both launch.
    # Review finding shown invalid: Run again reruns the whole source whatever a Use
    # latest press took before it, so one that arrives once a campaign press's claim
    # has committed launches just as it would after that press had finished.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": json.dumps(["run-group-rerun", str(source)])},
    )
    siblings = [group]
    if group.comparison_id is not None:
        siblings = list(
            await session.scalars(
                sa.select(RunGroup)
                .where(RunGroup.comparison_id == group.comparison_id)
                # Sibling i was stored under `<key>:<i>`, so this is launch order.
                .order_by(RunGroup.idempotency_key)
            )
        )
    position = siblings.index(group)
    key = _rerun_key(source, idempotency_key, scope)
    # A retried request replays before anything mutable, such as members, is read. Only
    # this source's own rerun replays: a first launch may sit under any key it chose.
    keyed = [key if group.comparison_id is None else f"{key}:{position}"]
    if newer and group.campaign_id is not None:
        keyed.append(campaign_launch_key(group.campaign_id, key))
    replayed = await session.scalar(
        sa.select(RunGroup.group_id).where(
            RunGroup.submitted_by == principal.user_id,
            RunGroup.idempotency_key.in_(keyed),
            RunGroup.launch_request["rerun_of"].astext == str(source),
        )
    )
    if replayed is not None:
        return RerunReplay(replayed)
    runs = stored_launch_runs(group, siblings, principal)
    if newer:
        # Only settled failures qualify, so the rest of the run may still be going.
        # Review finding shown invalid: Retry failed pressed as well is a second run
        # the user asked for, on the old version; once it starts, its slot is no
        # longer failed, so it is not offered here.
        return await _newer_versions_request(session, group, principal, key, runs[0])
    if await unsettled(session, [sibling.group_id for sibling in siblings]):
        raise RunGroupRefused(
            "this run is still going, or may yet retry a failed task; run it again "
            "once every task has finished"
        )
    selection = await _rerun_selection(session, group, principal)
    if group.comparison_id is None:
        return RunGroupSubmitRequest(
            dataset_id=group.dataset_id,
            custom_benchmark_id=group.custom_benchmark_id,
            selection=selection,
            idempotency_key=key,
            run=runs[0],
        )
    from ge_api.db.tables.task_qa import TaskQaProposal

    proposal_id = (group.launch_request or {}).get("qa_proposal_id")
    if proposal_id is None:
        proposal_id = await session.scalar(
            sa.select(TaskQaProposal.proposal_id).where(
                sa.or_(
                    TaskQaProposal.result["comparison_id"].astext == str(source),
                    TaskQaProposal.result.contains(
                        {"evaluation_history": [{"comparison_id": str(source)}]}
                    ),
                )
            )
        )
    return ComparisonRerun(
        RunGroupComparisonSubmitRequest(
            dataset_id=group.dataset_id,
            custom_benchmark_id=group.custom_benchmark_id,
            selection=selection,
            idempotency_key=key,
            runs=runs,
            qa_proposal_id=proposal_id,
        ),
        position=position,
        rerun_of=source,
    )


async def _newer_versions_request(
    session: AsyncSession,
    group: RunGroup,
    principal: Principal,
    key: str,
    run: RunGroupLaunchRequest,
) -> RunGroupSubmitRequest | CampaignRejoin:
    """The stored launch over the newer version of each failed task that has one; a
    campaign's run rejoins its campaign for those tasks' open tiles."""
    # At most the launch schema's own subset limit (#597, no new cap), in member order;
    # the rerun then holds those tasks, so the next press selects the rest.
    # Review finding shown invalid: a press that waited on the lock selects what no
    # rerun holds yet, so it runs the next tasks in member order, as a second press
    # does; every newer task still runs once, and the guide states the per-press limit.
    # Review finding shown invalid: a member added after this read is the same as a
    # press made just before it; this version runs and the source then offers that one.
    moved = (await newer_version_task_ids(session, group, principal))[
        :RUN_GROUP_SUBSET_LIMIT
    ]
    if not moved and group.campaign_id is not None:
        # A repeat of a press still launching finds its tiles claimed by its own join,
        # which replays that launch, so those claims are its tasks.
        held = await held_claims(session, group.campaign_id, key, principal.user_id)
        moved = [task_id for task_id, _ in held]
    if not moved:
        raise RunGroupRefused(
            "no failed task of this run has a newer version in its benchmark"
        )
    # It runs the benchmark's published newer versions; a draft named an old task.
    run = run.model_copy(update={"task_drafts": {}})
    if group.campaign_id is None:
        return RunGroupSubmitRequest(
            custom_benchmark_id=group.custom_benchmark_id,
            selection=RunGroupSubsetSelection(mode="subset", task_ids=moved),
            idempotency_key=key,
            run=run,
        )
    total = await session.scalar(
        sa.select(Campaign.task_total).where(Campaign.campaign_id == group.campaign_id)
    )
    # Review finding shown invalid: only a `starting` campaign is ever deleted, and this
    # one was just read live with an open tile, or holds this join's claims, so its row
    # exists; the assert narrows the type, as this package does throughout.
    assert total is not None
    return CampaignRejoin(
        campaign_id=group.campaign_id,
        request=CampaignJoinRequest(
            from_ordinal=0, to_ordinal=total - 1, idempotency_key=key, run=run
        ),
        only=frozenset(moved),
    )


async def require_rerun_of(
    session: AsyncSession, group_ids: list[UUID], rerun_of: UUID
) -> None:
    """Refuse a rerun answered with groups that are not that source's rerun: a first
    launch may sit under a rerun's stored key, with the very same launch."""
    # The submit set the marker on its groups; a session that does not autoflush
    # (production's) would otherwise count the rows as they were inserted.
    await session.flush()
    marked = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroup)
        .where(
            RunGroup.group_id.in_(group_ids),
            RunGroup.launch_request["rerun_of"].astext == str(rerun_of),
        )
    )
    if marked != len(set(group_ids)):
        raise RunGroupRefused(
            "this key was already used for another launch; run it again under a new key"
        )


def _rerun_key(
    source: UUID, idempotency_key: str, scope: RunGroupRerunScope = "all"
) -> str:
    """The key a rerun is stored under: the caller's key bound to the run or comparison
    it reruns and to its scope, so one key is one launch per source and action."""
    bound = hashlib.sha256(f"{source}:{idempotency_key}".encode()).hexdigest()
    return f"rerun-{bound}" if scope == "all" else f"rerun-latest-{bound}"


def _unsettled(
    of: sa.ColumnElement[bool], *, paused: bool = True
) -> sa.Select[tuple[bool]]:
    """One row when a current execution of the run groups *of* names is still going,
    or failed with its automatic retry undecided; *paused* False skips paused queues."""
    current = RunGroupAttemptCurrentExecution
    # The status alone: the runner's terminal status lands before results are ingested.
    going: sa.ColumnElement[bool] = JobSubmission.status.not_in(_FINAL)
    if not paused:
        # A pause holds the queue with no deadline, so a paused group's queued jobs are
        # not awaited; the jobs admission already claimed still run to their end.
        going = sa.or_(
            sa.and_(RunGroup.paused_at.is_(None), going),
            JobSubmission.status == RunStatus.RUNNING,
        )
    # Reviewed: a trial's standalone regrade in flight is not awaited. It regrades one
    # trial and runs no agent, so a rerun neither repeats its work nor replaces it.
    return (
        sa.select(sa.literal(True))
        .select_from(RunGroupAttemptSlot)
        .join(current, current.slot_id == RunGroupAttemptSlot.slot_id)
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id == current.slot_id,
                RunGroupAttemptExecution.attempt_number == current.attempt_number,
                RunGroupAttemptExecution.job_id == current.job_id,
            ),
        )
        .join(JobSubmission, JobSubmission.job_id == current.job_id)
        .join(RunGroup, RunGroup.group_id == RunGroupAttemptSlot.group_id)
        .where(
            of,
            sa.or_(
                going,
                # A cancelled group retries nothing, so nothing of it is awaited.
                sa.and_(
                    RunGroup.cancel_requested_at.is_(None),
                    awaiting_automatic_retry(),
                ),
            ),
        )
        # One row answers it, so a wide group is never read whole.
        .limit(1)
    )


async def unsettled(
    session: AsyncSession, group_ids: list[UUID], *, paused: bool = True
) -> bool:
    """Whether any current execution of *group_ids* is unsettled (`_unsettled`)."""
    # One array bind: a task family's runs can outnumber asyncpg's binds.
    named = RunGroupAttemptSlot.group_id == sa.any_(uuid_array(group_ids))
    return bool(await session.scalar(_unsettled(named, paused=paused)))


async def run_going_on(
    session: AsyncSession,
    families: Iterable[tuple[str, str]],
    counted: sa.ColumnElement[bool],
) -> bool:
    """Whether an unpaused run with a *counted* trial on one of these *families* is
    unsettled: a job still going, or a failed one awaiting its automatic retry."""
    # A run the board cannot count never marks it at its end (#1830), so holding the
    # board for one would leave it held after a lost run end until the next score.
    # Review (a viewer infers another owner's run) does not hold either: the score
    # mark and its reason already reach every reader the replica serves on main, and
    # what the status read tells the rest is noted at `analyze_stats._status`.
    # Review (a sibling job on a task this board lacks keeps it held) stands as decided:
    # the hold's unit is the run, which is what the notice tells users, and that run's
    # end builds every board holding a family it ran; binding to the board's tasks
    # would still hold it for a job kept going on one of them.
    found = sorted(set(families))
    if not found:
        return False
    # One statement: the runs are matched where the unsettled ones are found, so a
    # family's whole history is never listed to ask about the few still going.
    ran = aliased(RunGroupAttemptExecution)
    # A run holds once a counted trial of it lands; before that it adds nothing to
    # the board. The task is aliased so the visibility rule keeps its own `Task`.
    task = aliased(Task)
    on_family = (
        sa.select(sa.literal(1))
        .select_from(Trial)
        .join(ran, ran.job_id == Trial.job_id)
        .join(task, task.task_id == ran.task_id)
        .where(
            ran.group_id == RunGroupAttemptSlot.group_id,
            in_arrays(
                (task.org, task.name),
                text_array(org for org, _ in found),
                text_array(name for _, name in found),
            ),
            counted,
        )
        .correlate(RunGroupAttemptSlot)
        .exists()
    )
    return bool(await session.scalar(_unsettled(on_family, paused=False)))


async def _rerun_selection(
    session: AsyncSession, group: RunGroup, principal: Principal
) -> RunGroupAllSelection | RunGroupSubsetSelection:
    """All of the source when the launch selected all; otherwise the same tasks, each
    a custom benchmark's member it ran or, once that left, the name's newest member."""
    assert group.launch_request is not None
    if group.launch_request.get("selection_mode") == "all":
        return RunGroupAllSelection(mode="all")
    ran = list(
        await session.execute(
            sa.select(Task.task_id, Task.org, Task.name)
            .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
            .where(RunGroupTask.group_id == group.group_id)
            .order_by(RunGroupTask.ordinal)
        )
    )
    if group.custom_benchmark_id is None:
        return RunGroupSubsetSelection(
            mode="subset", task_ids=[task_id for task_id, _, _ in ran]
        )
    members = [
        task
        for _, task in await session.execute(
            member_rows_query(group.custom_benchmark_id, principal)
        )
    ]
    held = {task.task_id for task in members}
    newest = newest_by_name(members)
    # One member per task it ran, so a name with several versions never widens the run.
    # Reviewed: a task that left, whose name's newest member the run also ran, has no
    # member of its own to stand for it and is left out like any task that left; the
    # run goes on over the members still there, as a benchmark runs what it holds now.
    current: dict[UUID, None] = {}
    for task_id, org, name in ran:
        if task_id in held:
            current[task_id] = None
        elif (org, name) in newest:
            current[newest[org, name].task_id] = None
    if not current:
        raise RunGroupRefused("none of the tasks this run ran is in its benchmark now")
    return RunGroupSubsetSelection(mode="subset", task_ids=list(current))
