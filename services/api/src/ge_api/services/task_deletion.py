"""Owner deletion of one task version: its runs through owned-run deletion first,
then the version and the rows that only exist because of it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import Base
from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
    CustomBenchmark,
    CustomBenchmarkTask,
    ForkCatchup,
    JobSubmission,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
    ValidityGateRun,
)
from ge_api.db.tables.repo_sources import RepoImport, RepoImportTask, RepoSource
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.services.analyze_stats import mark_member_boards
from ge_api.services.benchmark_access import private_group
from ge_api.services.bundles import lock_task_identities
from ge_api.services.fork_run_returns import undo_return
from ge_api.services.human_review_access import lock_review_families, task_versions
from ge_api.services.job_deployment import launch_deployment
from ge_api.services.owned_run_deletion import (
    MAX_SELECTED_RUNS,
    delete_owned_runs,
    judge_added_to,
    preview_owned_deletion,
)
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.score_projection import project_then_mark
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

#: Only a version nobody else can see: a shared one may hold other people's runs.
DELETABLE = frozenset({TaskVisibility.PRIVATE})
#: Rows the delete removes itself: its benchmark, run group and import entries.
CLEARED = (CustomBenchmarkTask, RunGroupTask, RepoImportTask)
#: Cascading rows that mean someone else holds the version, so they refuse, not cascade.
HELD_BY_OTHERS = frozenset({"access_grants", "listing_sample_tasks", "submissions"})
#: Rows a cascade takes, by table: (column naming whose row it is, scope column), where
#: `task_id` holds this version and `group_id` a group the delete removes.
CASCADE_OWNERS = {
    "mcp_intake": ("submitted_by", "task_id"),
    "run_group_attempt_retry_requests": ("submitted_by", "task_id"),
    "analyses": ("submitted_by", "group_id"),
    "run_group_operator_retry_requests": ("submitted_by", "group_id"),
}
#: Cascading rows that are the owner's own grants or attestations about the version.
OWNERS_OWN = frozenset({"task_shares", "task_owner_trusts"})
#: Cascading children of the owner's group or runs (Add a judge requests, review rounds,
#: presentations, the group's own summary) go with them (2026-10-13 rule).
CHILDREN_OF_OWNERS = frozenset(
    {
        "run_group_additional_grading_requests",
        "human_review_collections",
        "human_review_presentations",
        "run_group_summaries",
    }
)
# Review note (PR 1171): a request in a surviving group keeps its job_ids. Purging
# sets `purged_at` and keeps the job row, so a replay names real rows and reports
# what the press queued, as `run_group_operator_retry_requests` does after a purge.
_ACTIVE = (RunStatus.PENDING, RunStatus.RUNNING)


class TaskDeletionRefused(ValueError):
    """The version cannot be deleted; the message says why."""


class TaskDeletionNotFound(LookupError):
    """No such task, or not the caller's: the same answer as the other task routes."""


def _blocking_columns() -> list[tuple[sa.Table, sa.Column, str]]:
    """Each reference to a task row that would block its delete or take someone
    else's rows with it, with the `tasks` column it names; derived from the schema."""
    tasks = Base.metadata.tables["tasks"]
    cleared = {model.__tablename__ for model in CLEARED}
    found = []
    for table in Base.metadata.tables.values():
        if table.name in cleared:
            continue
        for fk in table.foreign_keys:
            if fk.column.table is not tasks or table is tasks:
                continue
            ondelete = (fk.ondelete or "").upper()
            if table.name in HELD_BY_OTHERS or ondelete not in ("CASCADE", "SET NULL"):
                found.append((table, fk.parent, fk.column.name))
    return found


async def _owned_task(session: AsyncSession, owner_id: str, task_id: UUID) -> Task:
    """The caller's own deletable version, or a refusal naming why it is not."""
    task = await session.get(Task, task_id, populate_existing=True)
    if task is None or task.contributor_id != owner_id:
        raise TaskDeletionNotFound(f"no task {task_id} of yours to delete")
    if task.visibility not in DELETABLE:
        raise TaskDeletionRefused(
            f"task {task.org}/{task.name} v{task.version} is {task.visibility.value}; "
            "only a private version is deleted"
        )
    return task


async def _blockers(
    session: AsyncSession,
    task: Task,
    cleared: Mapping[str, sa.ColumnElement[bool] | None] | None = None,
) -> list[str]:
    """`table (rows)` for each reference the delete does not clear; `cleared` maps a
    table the caller empties itself to the rows it removes (None: all of them)."""
    cleared = cleared or {}
    tasks = Base.metadata.tables["tasks"]
    row = (
        (await session.execute(sa.select(tasks).where(tasks.c.task_id == task.task_id)))
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise TaskDeletionNotFound(f"no task {task.task_id} of yours to delete")
    held = []
    for table, column, target in _blocking_columns():
        value = row[target]
        if value is None or (table.name in cleared and cleared[table.name] is None):
            continue
        rows = sa.select(sa.func.count()).select_from(table).where(column == value)
        if (theirs := cleared.get(table.name)) is not None:
            rows = rows.where(sa.not_(theirs))
        count = await session.scalar(rows)
        if count:
            held.append(f"{table.name} ({count})")
    sole_groups = (
        sa.select(RunGroupTask.group_id)
        .group_by(RunGroupTask.group_id)
        .having(
            sa.func.count() == 1, sa.func.bool_or(RunGroupTask.task_id == task.task_id)
        )
    )
    sources = sa.select(Analysis.analysis_id).where(Analysis.group_id.in_(sole_groups))
    comparisons = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Analysis)
        .where(
            sa.or_(
                Analysis.baseline_analysis_id.in_(sources),
                Analysis.analysis_id.in_(
                    sa.select(AnalysisSource.analysis_id).where(
                        AnalysisSource.source_analysis_id.in_(sources)
                    )
                ),
            )
        )
    )
    followups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Analysis)
        .where(
            Analysis.previous_analysis_id.in_(sources),
            Analysis.analysis_id.not_in(sources),
        )
    )
    if comparisons:
        held.append(f"saved analysis comparisons ({comparisons})")
    if followups:
        held.append(f"saved analysis follow-ups ({followups})")
    if await session.scalar(sa.select(sa.exists(sources))):
        held.append("saved analyses; delete them first")
    return sorted(set(held))


async def _others(
    session: AsyncSession, task_id: UUID, owner_id: str, *, is_admin: bool = False
) -> list[str]:
    """What other people hold of this version: their runs, trials, benchmarks, run
    groups, imports, MCP intakes, or rows on a group the delete would remove."""
    pinned = sa.select(RunGroupTask.group_id).where(RunGroupTask.task_id == task_id)
    # `_shrink_run_groups` deletes a group whose only member is this version.
    sole = (
        sa.select(RunGroupTask.group_id)
        .where(RunGroupTask.group_id.in_(pinned))
        .group_by(RunGroupTask.group_id)
        .having(sa.func.count() == 1)
    )
    checks: dict[str, sa.Select] = {
        # A judge someone else added to the owner's run is its child and goes with it.
        "runs": sa.select(JobSubmission.job_id).where(
            JobSubmission.task_id == task_id,
            JobSubmission.submitted_by.is_distinct_from(owner_id),
            ~judge_added_to({owner_id}),
        ),
        "trials": sa.select(Trial.trial_id).where(
            Trial.task_id == task_id,
            Trial.submitted_by.is_distinct_from(owner_id),
            ~sa.exists().where(
                JobSubmission.job_id == Trial.job_id, judge_added_to({owner_id})
            ),
        ),
        "benchmarks": sa.select(CustomBenchmarkTask.benchmark_id)
        .join(CustomBenchmark)
        .where(
            CustomBenchmarkTask.task_id == task_id,
            CustomBenchmark.owner_id.is_distinct_from(owner_id),
        ),
        "run groups": sa.select(RunGroupTask.group_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(
            RunGroupTask.task_id == task_id,
            RunGroup.submitted_by.is_distinct_from(owner_id),
        ),
        "imports": sa.select(RepoImportTask.path)
        .join(RepoImport, RepoImport.import_id == RepoImportTask.import_id)
        .join(RepoSource, RepoSource.source_id == RepoImport.source_id)
        .where(
            RepoImportTask.task_id == task_id,
            RepoSource.owner_id.is_distinct_from(owner_id),
        ),
    }
    for name, (person, scope) in CASCADE_OWNERS.items():
        table = Base.metadata.tables[name]
        column = table.c[scope]
        match = column == task_id if scope == "task_id" else column.in_(sole)
        # A deleted author (NULL) is not the owner, so null-safe.
        checks[name] = sa.select(column).where(
            match, table.c[person].is_distinct_from(owner_id)
        )
    held = []
    for label, query in checks.items():
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(query.subquery())
        )
        if count:
            held.append(f"{count} of other people's {label}")
    if is_admin:
        return held
    # The owner's own published benchmark is frozen too, as `require_unpublished` says.
    published = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .join(CustomBenchmark)
        .where(
            CustomBenchmarkTask.task_id == task_id,
            CustomBenchmark.owner_id == owner_id,
            CustomBenchmark.published_at.is_not(None),
        )
    )
    if published:
        held.append(f"{published} published benchmark{'' if published == 1 else 's'}")
    return held


async def _runs(session: AsyncSession, task_id: UUID) -> list[JobSubmission]:
    """Harbor runs of this version not yet deleted: by job, or by a trial in it."""
    by_trial = sa.select(Trial.job_id).where(Trial.task_id == task_id)
    return list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                sa.or_(
                    JobSubmission.task_id == task_id,
                    JobSubmission.job_id.in_(by_trial),
                ),
                JobSubmission.kind == "harbor_run",
                JobSubmission.purged_at.is_(None),
            )
            .order_by(JobSubmission.job_id)
        )
    )


async def _admit(
    session: AsyncSession, owner_id: str, task_id: UUID, *, is_admin: bool = False
) -> tuple[Task, list[JobSubmission]]:
    """The owned version and its runs, refused while held or a run is live."""
    task = await _owned_task(session, owner_id, task_id)
    held = await _blockers(session, task) + await _others(
        session, task_id, owner_id, is_admin=is_admin
    )
    if held:
        raise TaskDeletionRefused(
            f"task {task.org}/{task.name} v{task.version} is still used by "
            + ", ".join(held)
        )
    runs = await _runs(session, task_id)
    gating = await session.scalar(
        sa.select(sa.func.count())
        .select_from(ValidityGateRun)
        .join(JobSubmission, JobSubmission.job_id == ValidityGateRun.job_id)
        .where(ValidityGateRun.task_id == task_id, JobSubmission.status.in_(_ACTIVE))
    )
    if gating:
        raise TaskDeletionRefused(
            "a validity gate run of this task is still queued or running; "
            "let it finish first"
        )
    if len(runs) > MAX_SELECTED_RUNS:
        raise TaskDeletionRefused(
            f"this task has {len(runs)} runs; delete all but {MAX_SELECTED_RUNS} "
            "from the runs page first"
        )
    if any(run.status in _ACTIVE for run in runs):
        raise TaskDeletionRefused(
            "a run of this task is still queued or running; cancel it or let it finish"
        )
    shared = await jobs_with_other_tasks(
        session, [run.job_id for run in runs], [task_id]
    )
    if shared:
        raise TaskDeletionRefused(
            f"{shared} of this task's runs also ran other tasks; "
            "delete those runs from the runs page first"
        )
    return task, runs


async def preview_task_deletion(
    session: AsyncSession, owner_id: str, task_id: UUID, *, is_admin: bool = False
) -> dict:
    """What deleting this version removes, and the run-deletion token that binds it."""
    task, runs = await _admit(session, owner_id, task_id, is_admin=is_admin)
    token = expires = None
    if runs:
        preview = await preview_owned_deletion(
            session, owner_id, [run.job_id for run in runs]
        )
        token, expires = preview["preview_token"], preview["expires_at"]
    trials = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Trial)
        .where(Trial.job_id.in_([run.job_id for run in runs]))
    )
    benchmarks = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CustomBenchmarkTask)
        .where(CustomBenchmarkTask.task_id == task_id)
    )
    groups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RunGroupTask)
        .where(RunGroupTask.task_id == task_id)
    )
    return {
        "task_id": task.task_id,
        "name": f"{task.org}/{task.name}",
        "version": task.version,
        "run_count": len(runs),
        "trial_count": trials or 0,
        "benchmark_count": benchmarks or 0,
        "run_group_count": groups or 0,
        "preview_token": token,
        "expires_at": expires,
    }


async def delete_task(
    session: AsyncSession,
    owner_id: str,
    task_id: UUID,
    preview_token: str | None,
    *,
    live_relay_store: LiveRelayStore,
    data_root: Path,
    is_admin: bool = False,
) -> dict:
    """Delete this version's previewed runs, then the version itself."""
    first, runs = await _admit(session, owner_id, task_id, is_admin=is_admin)
    org, name = first.org, first.name
    run_ids = {run.job_id for run in runs}
    deleted: list[UUID] = []
    if run_ids:
        if preview_token is None:
            raise TaskDeletionRefused("this task has runs; preview the deletion first")
        outcome = await delete_owned_runs(
            session,
            owner_id,
            preview_token,
            live_relay_store=live_relay_store,
            data_root=data_root,
            expected_job_ids=run_ids,
        )
        if outcome["failed_job_ids"]:
            raise TaskDeletionRefused(
                f"{len(outcome['failed_job_ids'])} runs could not be deleted; "
                "the task was kept, so preview again to retry them"
            )
        deleted = list(outcome["deleted_job_ids"])
    await lock_versions(session, [(org, name, task_id)])
    task, remaining = await _admit(session, owner_id, task_id, is_admin=is_admin)
    if remaining:
        raise TaskDeletionRefused("a new run of this task started; preview again")
    try:
        # The removal flushes before recalculating boards, so a row that landed since
        # the last check fails there, as it would at the commit.
        await remove_version(session, task)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise TaskDeletionRefused("the task changed; preview again") from exc
    return {"task_id": task_id, "deleted_job_ids": deleted}


def _same_scope(
    benchmark_id: UUID | None, owner: str | None, private: bool, deployment: str
) -> sa.ColumnElement[bool]:
    """The groups in one review scope, matched on indexed columns."""
    same_deployment = launch_deployment() == deployment
    if benchmark_id is None:
        return sa.and_(
            RunGroup.custom_benchmark_id.is_(None),
            RunGroup.submitted_by == owner,
            same_deployment,
        )
    on_benchmark = RunGroup.custom_benchmark_id == benchmark_id
    if private:
        return sa.and_(
            on_benchmark,
            RunGroup.submitted_by == owner,
            private_group(),
            same_deployment,
        )
    return sa.and_(on_benchmark, ~private_group(), same_deployment)


async def remove_version(
    session: AsyncSession, task: Task, removed: list[Removed] | None = None
) -> None:
    """Delete one version and the rows that only exist because of it, without
    committing; with *removed*, `mark_removed` marks its boards after the last."""
    task_id, family = task.task_id, (task.org, task.name)
    # Read before the version leaves its runs, which show again once it has.
    unhidden = await _hidden_beside(session, [task_id])
    # A benchmark also holds a version one of its launches pinned; read it before
    # `_shrink_run_groups` deletes that pin, or nothing could find the benchmark again.
    listed = list(
        await session.scalars(
            sa.select(CustomBenchmark)
            .where(
                sa.or_(
                    CustomBenchmark.benchmark_id.in_(
                        sa.select(CustomBenchmarkTask.benchmark_id).where(
                            CustomBenchmarkTask.task_id == task_id
                        )
                    ),
                    CustomBenchmark.benchmark_id.in_(
                        sa.select(RunGroup.custom_benchmark_id)
                        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
                        .where(RunGroupTask.task_id == task_id)
                    ),
                )
            )
            # By id, as other multi-benchmark refreshes: concurrent deletes then take
            # the boards' locks in one order.
            .order_by(CustomBenchmark.benchmark_id)
        )
    )
    # Read before anything removes a pin: a group holding only this version is
    # deleted below, and a draft revision that made one private cascades with it.
    affected = (
        await session.execute(
            sa.select(
                RunGroup.custom_benchmark_id,
                RunGroup.submitted_by,
                private_group().label("private"),
                launch_deployment().label("deployment"),
                # True when nothing else keeps the group private once this
                # version's pin, and its draft revision, go.
                sa.and_(
                    RunGroup.owner_only.is_(False),
                    ~sa.exists().where(
                        RunGroupTaskRevision.group_id == RunGroup.group_id,
                        RunGroupTaskRevision.task_id != task_id,
                    ),
                    sa.exists().where(
                        RunGroupTaskRevision.group_id == RunGroup.group_id,
                        RunGroupTaskRevision.task_id == task_id,
                    ),
                ).label("joins_shared"),
            )
            .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
            .where(
                RunGroupTask.task_id == task_id,
                RunGroupTask.review_snapshot.is_not(None),
            )
            .distinct()
        )
    ).all()
    # A group this version made private joins the shared scope once its draft
    # revision cascades away, so that scope's groups are selected too.
    affected_groups = (
        sa.select(RunGroup.group_id)
        .where(
            sa.or_(
                *(
                    _same_scope(benchmark_id, owner, private, deployment)
                    for benchmark_id, owner, private, deployment, _ in affected
                ),
                *(
                    _same_scope(benchmark_id, None, False, deployment)
                    for benchmark_id, _, _, deployment, joins_shared in affected
                    if joins_shared and benchmark_id is not None
                ),
            )
        )
        .distinct()
        if affected
        else None
    )
    await _shrink_run_groups(session, task_id)
    # Membership changed, as `set_member_order` and the other member paths record.
    await session.execute(
        sa.update(CustomBenchmark)
        .where(
            CustomBenchmark.benchmark_id.in_(
                sa.select(CustomBenchmarkTask.benchmark_id).where(
                    CustomBenchmarkTask.task_id == task_id
                )
            )
        )
        .values(updated_at=sa.func.now())
    )
    # An import reuses a done row's version by folder and tree; with its row gone the
    # next import reads the folder again and makes a fresh version.
    # Review (PR 844) asked to refuse archived memberships: no route unarchives, so a
    # refusal would strand the version for good; the preview counts every membership,
    # and the runs the archived benchmark showed go with the version either way.
    for model in CLEARED:
        await session.execute(sa.delete(model).where(model.task_id == task_id))
    # The rounds that held this version left with its slots, so the surviving
    # versions in those same review scopes compare again; other scopes did not.
    if affected_groups is not None:
        await session.execute(
            sa.update(RunGroupTask)
            .where(
                RunGroupTask.group_id.in_(affected_groups),
                RunGroupTask.task_id.in_(task_versions(family)),
                RunGroupTask.review_snapshot.is_not(None),
            )
            .values(review_prepared_at=None, review_claim_token=None)
        )
    # The predecessor now points past this version, so one version stays current.
    # Review note (PR 892): the session synchronizes this update into cached rows, so
    # removing several versions newest-first still reads each successor as rewired
    # (test_deleting_middle_versions_keeps_the_surviving_chain).
    await session.execute(
        sa.update(Task)
        .where(Task.superseded_by_task_id == task_id)
        .values(superseded_by_task_id=task.superseded_by_task_id)
    )
    # Before the row goes: a returned fork's boards are found through its return.
    await undo_return(session, task_id)
    await session.delete(task)
    await session.flush()
    # A catch-up above every surviving version could only reach a new version reusing
    # its number, which never caught up; one at or below it still covers descendants.
    await session.execute(
        sa.delete(ForkCatchup).where(
            ForkCatchup.org == family[0],
            ForkCatchup.name == family[1],
            ForkCatchup.from_version
            > sa.select(sa.func.coalesce(sa.func.max(Task.version), 0))
            .where(Task.org == family[0], Task.name == family[1])
            .scalar_subquery(),
        )
    )
    # Its runs went in their own commit, while it was still listed or pinned; the boards
    # that held it now compare without it, as a member removal recalculates.
    if removed is None:
        await mark_removed(session, [(listed, task_id, family, unhidden)])
    else:
        removed.append((listed, task_id, family, unhidden))


async def _hidden_beside(
    session: AsyncSession, task_ids: list[UUID]
) -> set[tuple[str, str]]:
    """The other tasks of the runs that only the unapproved versions among *task_ids*
    hide (`unapproved_group`), whose counts change once those versions go."""
    pinned, version = (
        aliased(RunGroupTask, name="pinned"),
        aliased(Task, name="version"),
    )
    kept, hiding = aliased(RunGroupTask, name="kept"), aliased(Task, name="hiding")
    still_hidden = (
        sa.exists()
        .where(
            kept.group_id == pinned.group_id,
            kept.task_id.not_in(task_ids),
            hiding.task_id == kept.task_id,
            hiding.generated_origin == GENERATED_ORIGIN_UNAPPROVED,
        )
        .correlate(pinned)
    )
    rows = await session.execute(
        sa.select(Task.org, Task.name)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .join(pinned, pinned.group_id == RunGroupTask.group_id)
        .join(version, version.task_id == pinned.task_id)
        .where(
            version.task_id.in_(task_ids),
            version.generated_origin == GENERATED_ORIGIN_UNAPPROVED,
            Task.task_id.not_in(task_ids),
            ~still_hidden,
        )
        .distinct()
    )
    return {(org, name) for org, name in rows.all()}


#: A removed version's benchmarks, id and family, which its boards are marked from, and
#: the tasks of the runs it hid.
Removed = tuple[list[CustomBenchmark], UUID, tuple[str, str], set[tuple[str, str]]]


async def mark_removed(session: AsyncSession, removed: Sequence[Removed]) -> None:
    """Project the queued family rows once, as a repoint's do before its first mark,
    then mark each benchmark that held a removed version, in id order."""
    from ge_api.services.canonical_task_counts import refresh_canonical_task_counts
    from ge_api.services.publication_ranking import refresh_publication_run_counts

    unhidden = set[tuple[str, str]]().union(*(row[3] for row in removed))
    held: dict[UUID, tuple[CustomBenchmark, dict[UUID, tuple[str, str]]]] = {}
    for listed, task_id, family, _ in removed:
        for benchmark in listed:
            held.setdefault(benchmark.benchmark_id, (benchmark, {}))[1][task_id] = (
                family
            )

    # Code rule 2 gives every function a docstring, a nested one included.
    async def mark() -> None:
        """Mark each benchmark that held a removed version, in id order, then recount
        the tasks of the runs these versions hid."""
        for benchmark_id in sorted(held):
            benchmark, changed = held[benchmark_id]
            await mark_member_boards(session, benchmark, changed, cause="removal")
        # No job of these tasks changed, so nothing queues them; recounted before any
        # campaign lock, as a score commit does.
        if unhidden:
            await refresh_publication_run_counts(session, families=unhidden)
            await refresh_canonical_task_counts(session, families=unhidden)

    # The drain locks the publications of *unhidden* with its own, in one statement: a
    # commit counted in both could otherwise hold one while this delete holds the other.
    await project_then_mark(session, mark, sorted(held), recounts=unhidden)


async def _shrink_run_groups(session: AsyncSession, task_id: UUID) -> None:
    """Take this version out of each run group's frozen counts; a group pinning only
    this version is deleted, since its runs went with the version's."""
    groups = await session.scalars(
        sa.select(RunGroup)
        .join(RunGroupTask, RunGroupTask.group_id == RunGroup.group_id)
        .where(RunGroupTask.task_id == task_id)
        .order_by(RunGroup.group_id)
        .with_for_update(of=RunGroup)
    )
    for group in groups:
        if group.selected_task_count <= 1:
            await session.delete(group)
            continue
        group.selected_task_count -= 1
        group.planned_trial_count = (
            group.selected_task_count * group.target_count * group.n_attempts
        )


async def jobs_with_other_tasks(
    session: AsyncSession, job_ids: list[UUID], task_ids: list[UUID]
) -> int:
    """How many of *job_ids* also ran a task outside *task_ids*: run deletion purges a
    whole job, so such a job would take another task's trials with it."""
    return (
        await session.scalar(
            sa.select(sa.func.count(sa.distinct(Trial.job_id))).where(
                Trial.job_id.in_(job_ids),
                # A trial of a never-indexed bundle has no task_id and is another task.
                sa.or_(Trial.task_id.is_(None), Trial.task_id.not_in(task_ids)),
            )
        )
        or 0
    )


async def lock_versions(
    session: AsyncSession, versions: list[tuple[str, str, UUID]]
) -> None:
    """Lock (org, name, task_id) versions for removal: identities, review families,
    benchmarks by id, task and rewired rows, groups (as save and launch do), members."""
    task_ids = [task_id for _, _, task_id in versions]
    # A version save takes the identity before its benchmarks, and a launch holds its
    # benchmark FOR SHARE before it needs the task, so this order meets both.
    await lock_task_identities(session, ((org, name) for org, name, _ in versions))
    # Before any row the review cascade reaches, so review writers wait here (STA-900).
    await lock_review_families(session, ((org, name) for org, name, _ in versions))
    await session.execute(
        sa.select(CustomBenchmark.benchmark_id)
        .where(
            CustomBenchmark.benchmark_id.in_(
                sa.select(CustomBenchmarkTask.benchmark_id).where(
                    CustomBenchmarkTask.task_id.in_(task_ids)
                )
            )
        )
        .order_by(CustomBenchmark.benchmark_id)
        .with_for_update()
    )
    from ge_api.services.canonical_task_counts import lock_task_rows, lock_task_writes

    # A removal rewires each predecessor to its successor (`remove_version`), whose
    # foreign-key check takes the surviving successor, so all three lock in one pass.
    # Review (2026-12-06, pre-push): read unlocked, but stable: every other writer
    # supersedes only with a version it just inserted, under the identity lock above.
    predecessors = await session.execute(
        sa.select(Task.task_id).where(Task.superseded_by_task_id.in_(task_ids))
    )
    rewired = [task_id for (task_id,) in predecessors.all()]
    successors = await session.execute(
        sa.select(Task.superseded_by_task_id).where(
            Task.task_id.in_(task_ids), Task.superseded_by_task_id.is_not(None)
        )
    )
    # The removed rows' lock blocks a launch's foreign-key check until the delete ends.
    await lock_task_rows(
        session,
        deleted=task_ids,
        tasks=rewired,
        referenced=[task_id for (task_id,) in successors.all()],
    )
    # Locked too: a row filed on a group the delete removes would go by cascade.
    await session.execute(
        sa.select(RunGroup.group_id)
        .where(
            RunGroup.group_id.in_(
                sa.select(RunGroupTask.group_id).where(
                    RunGroupTask.task_id.in_(task_ids)
                )
            )
        )
        .order_by(RunGroup.group_id)
        .with_for_update()
    )
    # Then the member rows and keys the removal's deletes write (`lock_order.py`), and
    # the member rows its recount of the runs it unhides writes.
    unhidden = await _hidden_beside(session, task_ids)
    await lock_task_writes(
        session,
        tasks=[*task_ids, *rewired],
        families=[*((org, name) for org, name, _ in versions), *sorted(unhidden)],
    )
