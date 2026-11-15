"""Zero's read grants: each served row's readers, written in the commit that changes
what decides them, by the same rules `/sync/authorize` applies per request."""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import array as pg_array
from sqlalchemy.dialects.postgresql import array_agg
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_session, async_sessionmaker
from sqlalchemy.orm import Session, aliased
from sqlalchemy.util import await_only

from ge_api.db.base import in_arrays, text_array, uuid_array
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    AnalysisSource,
    AnalysisTrial,
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetModelStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    AnalyzeModelStats,
    Campaign,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    ImprovementIssue,
    JobSubmission,
    LeaderboardGroup,
    LeaderboardModelSettings,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    TaskShare,
    Trial,
    User,
    UserCapability,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.db.tables.zero_grants import ZeroGrantDirty, ZeroGrantee, ZeroReadGrant
from ge_api.services.identity import tombstoned
from ge_core.ports.identity import Capability, Principal, Role

if TYPE_CHECKING:
    from ge_api.services.sync_reads import ResourceKind

logger = logging.getLogger(__name__)

#: Every active account reads as this grantee.
EVERYONE = "*"
#: The two principal classes the read rules tell apart (they read only `is_admin`).
MEMBERS, ADMINS = "class:member", "class:admin"
#: A member and an admin owning, submitting and sharing nothing: a class's probe.
PROBES = {
    MEMBERS: Principal(user_id="zero-grant:member", role=Role.CONTRIBUTOR),
    ADMINS: Principal(user_id="zero-grant:admin", role=Role.ADMIN),
}
CLASSES = (EVERYONE, MEMBERS, ADMINS)

Rule = Callable[[AsyncSession, Principal, set[UUID]], Awaitable[set[UUID]]]
Fanout = Callable[[Any], sa.Select[Any] | sa.CompoundSelect[Any]]
#: (resource id, account) pairs: who may read a resource apart from their class.
Holders = Callable[[Any], list[sa.Select[Any]]]


@dataclass(frozen=True)
class GrantKind:
    """One kind Zero serves: its read rule, every id it has, the ids a dirty subject
    of each prefix changes, and its holders; the next kind is a `GRANT_KINDS` row."""

    kind: str
    rule: Rule
    every: sa.Select[Any] | sa.CompoundSelect[Any]
    fanout: Mapping[str, Fanout]
    holders: Holders | None


def _in(column: Any, ids: Any) -> Any:
    """*column* among *ids*: a subquery as is, a list in one array bind."""
    if isinstance(ids, sa.Select | sa.CompoundSelect | sa.ScalarSelect):
        return column.in_(ids)
    return column == sa.any_(uuid_array(ids))


def _ids(column: Any) -> Fanout:
    """A subject names the kind's own id column."""
    return lambda ids: sa.select(column).where(_in(column, ids))


def _via(column: Any, key: Any) -> Fanout:
    """A subject names *key*; the kind's ids are *column* on the same rows."""
    return lambda ids: sa.select(column).where(_in(key, ids), column.is_not(None))


def _jobs_of_groups(ids: list[UUID]) -> sa.Select[tuple[UUID]]:
    """The jobs a run group holds, directly or as an attempt execution."""
    return (
        sa.union(
            sa.select(RunGroupJob.job_id).where(_in(RunGroupJob.group_id, ids)),
            sa.select(RunGroupAttemptExecution.job_id).where(
                _in(RunGroupAttemptExecution.group_id, ids)
            ),
        )
        .subquery()
        .select()
    )


def _groups_of_tasks(ids: list[UUID]) -> sa.Select[tuple[UUID]]:
    """The run groups whose task set or revisions name these tasks."""
    return (
        sa.union(
            sa.select(RunGroupTask.group_id).where(_in(RunGroupTask.task_id, ids)),
            sa.select(RunGroupTaskRevision.group_id).where(
                _in(RunGroupTaskRevision.task_id, ids)
            ),
        )
        .subquery()
        .select()
    )


def _jobs_of_tasks(ids: list[UUID]) -> sa.Select[tuple[UUID]]:
    """The jobs that ran these tasks, and those of groups naming them."""
    return (
        sa.union(
            sa.select(JobSubmission.job_id).where(_in(JobSubmission.task_id, ids)),
            _jobs_of_groups(sa.select(_groups_of_tasks(ids).subquery().c[0])),  # type: ignore[arg-type]
        )
        .subquery()
        .select()
    )


def _benchmark_tasks(ids: list[UUID]) -> sa.Select[tuple[UUID]]:
    """The tasks a custom benchmark holds."""
    return sa.select(CustomBenchmarkTask.task_id).where(
        _in(CustomBenchmarkTask.benchmark_id, ids)
    )


def _benchmark_groups(ids: list[UUID]) -> sa.Select[tuple[UUID]]:
    """The run groups launched on a custom benchmark."""
    return sa.select(RunGroup.group_id).where(_in(RunGroup.custom_benchmark_id, ids))


def _descendants(reach: sa.Select[Any] | sa.CompoundSelect[Any]) -> sa.Select[Any]:
    """*reach*'s jobs and each job that retried, graded or came from one: `_job_holders`
    walks that lineage up, so a holder change there moves each of them."""
    child, source = aliased(JobSubmission), aliased(Trial)
    tree = sa.select(reach.subquery().c[0].label("job_id")).cte(recursive=True)
    tree = tree.union(
        sa.select(child.job_id)
        .outerjoin(source, source.trial_id == child.retry_of_trial_id)
        .join(
            tree,
            sa.or_(
                child.retry_of_job_id == tree.c.job_id,
                child.source_agent_job_id == tree.c.job_id,
                source.job_id == tree.c.job_id,
            ),
        )
    )
    return sa.select(tree.c.job_id)


def _descending(fanout: Fanout) -> Fanout:
    """*fanout* with the lineage `_descendants` adds."""
    return lambda ids: _descendants(fanout(ids))


def _job_subjects() -> dict[str, Fanout]:
    """Every subject that moves a job's rule, as the job ids it reaches."""
    direct: dict[str, Fanout] = {
        "job": _ids(JobSubmission.job_id),
        "trial": _via(Trial.job_id, Trial.trial_id),
        "task": _jobs_of_tasks,
        "group": _jobs_of_groups,
        "benchmark": lambda ids: _jobs_of_groups(
            sa.select(_benchmark_groups(ids).subquery().c[0])  # type: ignore[arg-type]
        ).union(_jobs_of_tasks(sa.select(_benchmark_tasks(ids).subquery().c[0]))),  # type: ignore[arg-type]
    }
    return {p: _descending(f) for p, f in direct.items()}


def _trial_subjects() -> dict[str, Fanout]:
    """A trial moves with its job's subjects, and with the trial a grading retried."""
    jobs = _job_subjects()

    def trials_of(prefix: str) -> Fanout:
        """The trials of the jobs *prefix* reaches."""
        return lambda ids: sa.select(Trial.trial_id).where(
            Trial.job_id.in_(jobs[prefix](ids).subquery().select())
        )

    fanout = {prefix: trials_of(prefix) for prefix in jobs}
    fanout["trial"] = lambda ids: (
        sa.union(
            sa.select(Trial.trial_id).where(_in(Trial.trial_id, ids)),
            sa.select(Trial.trial_id).where(
                Trial.job_id.in_(
                    _descendants(
                        sa.select(JobSubmission.job_id).where(
                            _in(JobSubmission.retry_of_trial_id, ids)
                        )
                    )
                )
            ),
        )
        .subquery()
        .select()
    )
    return fanout


def _group_subjects() -> dict[str, Fanout]:
    """Every subject that moves a run group's read or list rule."""
    return {
        "group": _ids(RunGroup.group_id),
        "task": _groups_of_tasks,
        "benchmark": _benchmark_groups,
    }


def _task_subjects() -> dict[str, Fanout]:
    """Every subject that moves a task's rule."""
    return {"task": _ids(Task.task_id), "benchmark": _benchmark_tasks}


def _agg(reach: sa.Select[Any] | sa.CompoundSelect[Any]) -> Any:
    """A fan-out's ids as one `uuid[]`, NULL when it reaches none."""
    found = reach.subquery()
    return sa.select(array_agg(found.c[0])).scalar_subquery()


def _text_agg(reach: sa.Select[Any] | sa.CompoundSelect[Any]) -> Any:
    """A fan-out's ids as one `text[]`, to match ids a JSON context names."""
    found = reach.subquery()
    return sa.select(array_agg(sa.cast(found.c[0], sa.Text))).scalar_subquery()


def _refined(prefix: str, ids: list[UUID]) -> Any:
    """The analyses whose refinement context names a task, run or job *prefix* reaches
    or whose conversation is on a benchmark it names: `authorize_context` reads them."""
    tasks, groups, jobs = _task_subjects(), _group_subjects(), _job_subjects()
    named = []
    if prefix in tasks:
        named.append(
            SkillRefinement.context["task_ids"].op("?|")(_text_agg(tasks[prefix](ids)))
        )
    if prefix in jobs:
        reached = jobs[prefix](ids).subquery()
        named.append(
            SkillRefinement.context["job_ids"].op("?|")(_text_agg(reached.select()))
        )
        holding = sa.select(RunGroupJob.group_id).where(
            RunGroupJob.job_id.in_(reached.select())
        )
        named.append(SkillRefinement.context["group_ids"].op("?|")(_text_agg(holding)))
    if prefix in groups:
        named.append(
            SkillRefinement.context["group_ids"].op("?|")(
                _text_agg(groups[prefix](ids))
            )
        )
    if prefix == "benchmark":
        named.append(_in(TaskQaSession.benchmark_id, ids))
    if not named:
        return None
    refinements = (
        sa.select(SkillRefinement.analysis_id, SkillRefinement.candidate_overlay_id)
        .join(TaskQaSession, TaskQaSession.session_id == SkillRefinement.session_id)
        .where(sa.or_(*named))
        .subquery()
    )
    return sa.select(Analysis.analysis_id).where(
        sa.or_(
            Analysis.analysis_id.in_(sa.select(refinements.c.analysis_id)),
            Analysis.skill_overlay_id.in_(
                sa.select(refinements.c.candidate_overlay_id)
            ),
        )
    )


def _analysis_subjects() -> dict[str, Fanout]:
    """An analysis moves with its row, with the readability of the runs, jobs and
    trials it read, with its sources, and with its refinement's context."""
    trials, groups, jobs = _trial_subjects(), _group_subjects(), _job_subjects()

    def direct(prefix: str, ids: list[UUID]) -> Any:
        """The analyses *prefix* reaches through what each one read."""
        reached = []
        if prefix == "analysis":
            reached.append(_in(Analysis.analysis_id, ids))
        if prefix in groups:
            reached.append(
                Analysis.group_id.in_(groups[prefix](ids).subquery().select())
            )
        if prefix in jobs:
            reached.append(
                Analysis.analysis_id.in_(
                    sa.select(AnalysisJob.analysis_id).where(
                        AnalysisJob.job_id.in_(jobs[prefix](ids).subquery().select())
                    )
                )
            )
        if prefix in trials:
            reached.append(
                Analysis.analysis_id.in_(
                    sa.select(AnalysisTrial.analysis_id).where(
                        AnalysisTrial.trial_id.in_(
                            trials[prefix](ids).subquery().select()
                        )
                    )
                )
            )
        refined = _refined(prefix, ids)
        if refined is not None:
            reached.append(Analysis.analysis_id.in_(refined))
        return sa.select(Analysis.analysis_id).where(sa.or_(*reached))

    def reach(prefix: str) -> Fanout:
        """Those analyses, and the comparisons that read any of them as a source."""
        return lambda ids: sa.union(
            direct(prefix, ids),
            sa.select(AnalysisSource.analysis_id).where(
                AnalysisSource.source_analysis_id.in_(
                    direct(prefix, ids).subquery().select()
                )
            ),
        )

    prefixes = {"analysis", *groups, *jobs, *trials, *_task_subjects()}
    return {prefix: reach(prefix) for prefix in prefixes}


def _issue_subjects() -> dict[str, Fanout]:
    """An issue moves with the analysis that raised it."""
    analyses = _analysis_subjects()
    return {
        prefix: (
            lambda ids, reach=reach: sa.select(ImprovementIssue.issue_id).where(
                ImprovementIssue.origin_analysis_id.in_(reach(ids).subquery().select())
            )
        )
        for prefix, reach in analyses.items()
    } | {"issue": _ids(ImprovementIssue.issue_id)}


def _campaign_subjects() -> dict[str, Fanout]:
    """A campaign moves with its row, its dataset's members and its benchmark."""
    return {
        "campaign": _ids(Campaign.campaign_id),
        "dataset": _via(Campaign.campaign_id, Campaign.dataset_id),
        "benchmark": _via(Campaign.campaign_id, Campaign.custom_benchmark_id),
        "task": lambda ids: sa.select(Campaign.campaign_id).where(
            Campaign.dataset_id.in_(
                sa.select(CanonicalDatasetTask.dataset_id).where(
                    _in(CanonicalDatasetTask.task_id, ids)
                )
            )
        ),
    }


#: Every table holding a stored board, with its owner column and that owner's prefix;
#: `board_id` names a row in all six, and four also store a page.
BOARD_TABLES: tuple[tuple[Any, Any, str], ...] = (
    (AnalyzeGroupStats, AnalyzeGroupStats.benchmark_id, "benchmark"),
    (AnalyzeJudgeStats, AnalyzeJudgeStats.benchmark_id, "benchmark"),
    (AnalyzeModelStats, AnalyzeModelStats.benchmark_id, "benchmark"),
    (AnalyzeDatasetStats, AnalyzeDatasetStats.dataset_id, "dataset"),
    (AnalyzeDatasetJudgeStats, AnalyzeDatasetJudgeStats.dataset_id, "dataset"),
    (AnalyzeDatasetModelStats, AnalyzeDatasetModelStats.dataset_id, "dataset"),
)
PAGE_TABLES = tuple(row for row in BOARD_TABLES if hasattr(row[0], "page_id"))


def _stored_subjects(column: str) -> dict[str, Fanout]:
    """A board or page moves with its row, its mark, its owner, and the readability of
    every trial, run and task it covers."""
    tables = BOARD_TABLES if column == "board_id" else PAGE_TABLES
    trials, groups, tasks = _trial_subjects(), _group_subjects(), _task_subjects()

    def matches(table: Any, owner: Any, owns: str, prefix: str, ids: list[UUID]) -> Any:
        """One table's rows that *prefix* over *ids* reaches."""
        reached = []
        if prefix == "board":
            reached.append(_in(table.board_id, ids))
        if prefix == "page" and hasattr(table, "page_id"):
            reached.append(_in(table.page_id, ids))
        if prefix == owns:
            reached.append(_in(owner, ids))
        if prefix in trials:
            covered = _agg(trials[prefix](ids))
            reached.append(table.trial_ids.overlap(covered))
            if hasattr(table, "page_trial_ids"):
                reached.append(table.page_trial_ids.overlap(covered))
        if prefix in groups:
            covered = _agg(groups[prefix](ids))
            reached.append(table.run_group_ids.overlap(covered))
            if hasattr(table, "named_run_group_ids"):
                reached.append(table.named_run_group_ids.overlap(covered))
        if prefix in tasks and hasattr(table, "task_ids"):
            reached.append(table.task_ids.overlap(_agg(tasks[prefix](ids))))
        return sa.or_(*reached) if reached else None

    def reach(prefix: str) -> Fanout:
        """The stored ids *prefix* reaches across the tables."""
        return lambda ids: sa.union(
            *(
                sa.select(getattr(table, column)).where(
                    getattr(table, column).is_not(None), found
                )
                for table, owner, owns in tables
                if (found := matches(table, owner, owns, prefix, ids)) is not None
            )
        )

    prefixes = {"board", "benchmark", "dataset", *trials, *groups, *tasks}
    if column == "page_id":
        prefixes.add("page")
    return {prefix: reach(prefix) for prefix in prefixes}


def _every_stored(column: str) -> sa.CompoundSelect[Any]:
    """Every board or page id across the stored tables."""
    tables = BOARD_TABLES if column == "board_id" else PAGE_TABLES
    return sa.union(
        *(
            sa.select(getattr(table, column)).where(getattr(table, column).is_not(None))
            for table, _owner, _owns in tables
        )
    )


def _people() -> Any:
    """Each benchmark's owner and sharers, the accounts `shared_group` and
    `shared_task` admit beyond a class."""
    return sa.union(
        sa.select(CustomBenchmark.benchmark_id, CustomBenchmark.owner_id),
        sa.select(CustomBenchmarkShare.benchmark_id, CustomBenchmarkShare.user_id),
    ).subquery()


def _through(resource: Any, dep: Any, where: Any, pairs: Holders) -> sa.Select[Any]:
    """The holders of the *dep* each resource names, held on the resource."""
    reached = sa.union(*pairs(sa.select(dep).where(where))).subquery()
    return (
        sa.select(resource, reached.c[1])
        .join(reached, reached.c[0] == dep)
        .where(where)
    )


def _task_holders(ids: Any) -> list[sa.Select[Any]]:
    """A task's contributor, its sharers, and the sharers of benchmarks holding it."""
    people = _people()
    return [
        sa.select(Task.task_id, Task.contributor_id).where(_in(Task.task_id, ids)),
        sa.select(TaskShare.task_id, TaskShare.user_id).where(
            _in(TaskShare.task_id, ids)
        ),
        sa.select(CustomBenchmarkTask.task_id, people.c[1])
        .join(people, people.c[0] == CustomBenchmarkTask.benchmark_id)
        .where(_in(CustomBenchmarkTask.task_id, ids)),
    ]


def _group_holders(ids: Any) -> list[sa.Select[Any]]:
    """A group's submitter and its benchmark's owner and sharers."""
    people = _people()
    return [
        sa.select(RunGroup.group_id, RunGroup.submitted_by).where(
            _in(RunGroup.group_id, ids)
        ),
        sa.select(RunGroup.group_id, people.c[1])
        .join(people, people.c[0] == RunGroup.custom_benchmark_id)
        .where(_in(RunGroup.group_id, ids)),
    ]


def _job_holders(ids: Any) -> list[sa.Select[Any]]:
    """The submitters of a job and of every run it retried or came from, and the
    holders of each group holding one; `shared_job` walks the same lineage."""
    child, source = aliased(JobSubmission), aliased(Trial)
    chain = (
        sa.select(JobSubmission.job_id.label("origin"), JobSubmission.job_id)
        .where(_in(JobSubmission.job_id, ids))
        .cte(recursive=True)
    )
    chain = chain.union(
        sa.select(
            chain.c.origin,
            sa.func.unnest(
                pg_array(
                    [child.retry_of_job_id, child.source_agent_job_id, source.job_id]
                )
            ),
        )
        .select_from(chain)
        .join(child, child.job_id == chain.c.job_id)
        .outerjoin(source, source.trial_id == child.retry_of_trial_id)
    )
    held = sa.union(
        sa.select(RunGroupJob.group_id, RunGroupJob.job_id),
        sa.select(RunGroupAttemptExecution.group_id, RunGroupAttemptExecution.job_id),
    ).subquery()
    groups = sa.union(
        *_group_holders(
            sa.select(held.c[0]).where(held.c[1].in_(sa.select(chain.c.job_id)))
        )
    ).subquery()
    return [
        sa.select(chain.c.origin, JobSubmission.submitted_by).join(
            JobSubmission, JobSubmission.job_id == chain.c.job_id
        ),
        sa.select(chain.c.origin, groups.c[1])
        .join(held, held.c[1] == chain.c.job_id)
        .join(groups, groups.c[0] == held.c[0]),
    ]


def _trial_holders(ids: Any) -> list[sa.Select[Any]]:
    """A trial's submitter and its job's holders, the graded run's owner among them."""
    where, graded = _in(Trial.trial_id, ids), aliased(Trial)
    return [
        sa.select(Trial.trial_id, Trial.submitted_by).where(where),
        _through(Trial.trial_id, Trial.job_id, where, _job_holders),
        sa.select(Trial.trial_id, graded.submitted_by)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .join(graded, graded.trial_id == JobSubmission.retry_of_trial_id)
        .where(where),
    ]


def _analysis_holders(ids: Any, sources: bool = True) -> list[sa.Select[Any]]:
    """An analysis's launcher, the holders of what it read, its refinement
    conversation's owner, and for a comparison, its sources' holders."""
    where = _in(Analysis.analysis_id, ids)
    found = [
        sa.select(Analysis.analysis_id, Analysis.submitted_by).where(where),
        _through(Analysis.analysis_id, Analysis.group_id, where, _group_holders),
        _through(
            AnalysisJob.analysis_id,
            AnalysisJob.job_id,
            _in(AnalysisJob.analysis_id, ids),
            _job_holders,
        ),
        _through(
            AnalysisTrial.analysis_id,
            AnalysisTrial.trial_id,
            _in(AnalysisTrial.analysis_id, ids),
            _trial_holders,
        ),
        sa.select(Analysis.analysis_id, TaskQaSession.owner_id)
        .join(
            SkillRefinement,
            sa.or_(
                SkillRefinement.analysis_id == Analysis.analysis_id,
                SkillRefinement.candidate_overlay_id == Analysis.skill_overlay_id,
            ),
        )
        .join(TaskQaSession, TaskQaSession.session_id == SkillRefinement.session_id)
        .where(where),
    ]
    if sources:
        found.append(
            _through(
                AnalysisSource.analysis_id,
                AnalysisSource.source_analysis_id,
                _in(AnalysisSource.analysis_id, ids),
                lambda named: _analysis_holders(named, sources=False),
            )
        )
    return found


def _issue_holders(ids: Any) -> list[sa.Select[Any]]:
    """An issue is held by those holding the analysis that raised it."""
    return [
        _through(
            ImprovementIssue.issue_id,
            ImprovementIssue.origin_analysis_id,
            _in(ImprovementIssue.issue_id, ids),
            _analysis_holders,
        )
    ]


#: Each stored coverage column, and the kind whose per-account rows it inherits.
COVERED = (
    ("trial_ids", "trial"),
    ("page_trial_ids", "trial"),
    ("run_group_ids", "run_group"),
    ("named_run_group_ids", "run_group"),
    ("task_ids", "task"),
)


def _stored_holders(column: str) -> Holders:
    """A board or page is held by its saved groups' creators, its benchmark's owner
    and sharers, and whoever holds a per-account row on what it covers."""
    tables = BOARD_TABLES if column == "board_id" else PAGE_TABLES

    def holders(ids: Any) -> list[sa.Select[Any]]:
        """The (stored id, account) pairs across the stored tables."""
        people, found = _people(), []
        for table, owner, owns in tables:
            stored = getattr(table, column)
            where = sa.and_(_in(stored, ids), stored.is_not(None))
            if owns == "benchmark":
                found.append(
                    sa.select(stored, people.c[1])
                    .join(people, people.c[0] == owner)
                    .where(where)
                )
            for saved in (LeaderboardGroup, LeaderboardModelSettings):
                key = (
                    saved.custom_benchmark_id
                    if owns == "benchmark"
                    else saved.dataset_id
                )
                found.append(
                    sa.select(stored, saved.created_by)
                    .join(saved, key == owner)
                    .where(where)
                )
            found += [
                sa.select(stored, ZeroReadGrant.grantee)
                .join(
                    ZeroReadGrant,
                    sa.and_(
                        ZeroReadGrant.kind == kind,
                        ZeroReadGrant.resource_id == sa.any_(getattr(table, array)),
                    ),
                )
                .where(where, ZeroReadGrant.grantee.not_in(CLASSES))
                for array, kind in COVERED
                if hasattr(table, array)
            ]
        return found

    return holders


def _read_kind_rule(asked: str, kind: ResourceKind) -> Rule:
    """The `/sync/authorize` loader for *asked*, answering for *kind*."""
    from ge_api.services.sync_reads import READ_KINDS

    [row] = [row for row in READ_KINDS if row.asked == asked]

    async def rule(
        session: AsyncSession, principal: Principal, ids: set[UUID]
    ) -> set[UUID]:
        """The ids of *kind* the viewer may read now."""
        return set((await row.load(session, principal, ids)).get(kind, ()))

    return rule


async def _list_rule(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The groups the viewer may list, by the REST list's rule."""
    from ge_api.services.run_groups import group_list_visibility

    found = await session.scalars(
        sa.select(RunGroup.group_id).where(
            _in(RunGroup.group_id, ids), *group_list_visibility(principal)
        )
    )
    return set(found)


async def _page_rule(
    session: AsyncSession, principal: Principal, ids: set[UUID]
) -> set[UUID]:
    """The stored pages the viewer may read, each asked as its own selection."""
    from ge_api.services.sync_reads import (
        DatasetPageSelection,
        ModelPageSelection,
        PageSelection,
        readable_pages,
    )

    selections: list[PageSelection | DatasetPageSelection | ModelPageSelection] = []
    rows = await session.execute(
        sa.select(
            AnalyzeGroupStats.benchmark_id,
            AnalyzeGroupStats.group_id,
            AnalyzeGroupStats.partition_id,
        ).where(_in(AnalyzeGroupStats.page_id, ids))
    )
    selections += [
        PageSelection(benchmark_id=b, group_id=g, partition_id=p) for b, g, p in rows
    ]
    rows = await session.execute(
        sa.select(
            AnalyzeDatasetStats.dataset_id,
            AnalyzeDatasetStats.group_id,
            AnalyzeDatasetStats.partition_id,
        ).where(_in(AnalyzeDatasetStats.page_id, ids))
    )
    selections += [
        DatasetPageSelection(dataset_id=d, group_id=g, partition_id=p)
        for d, g, p in rows
    ]
    owners: tuple[tuple[Any, Literal["benchmark", "dataset"]], ...] = (
        (AnalyzeModelStats, "benchmark"),
        (AnalyzeDatasetModelStats, "dataset"),
    )
    for table, owner in owners:
        found = await session.scalars(
            sa.select(table.settings_id).where(_in(table.page_id, ids))
        )
        selections += [ModelPageSelection(settings_id=s, owner=owner) for s in found]
    allowed = await readable_pages(session, principal, selections, start=False)
    return {UUID(page["page_id"]) for page in allowed if page["page_id"]} & ids


GRANT_KINDS: tuple[GrantKind, ...] = (
    GrantKind(
        "task",
        _read_kind_rule("task", "task"),
        sa.select(Task.task_id),
        {
            "task": _ids(Task.task_id),
            "benchmark": _benchmark_tasks,
        },
        _task_holders,
    ),
    GrantKind(
        "trial",
        _read_kind_rule("trial", "trial"),
        sa.select(Trial.trial_id),
        _trial_subjects(),
        _trial_holders,
    ),
    GrantKind(
        "job",
        _read_kind_rule("job", "job"),
        sa.select(JobSubmission.job_id),
        _job_subjects(),
        _job_holders,
    ),
    GrantKind(
        "run_group",
        _read_kind_rule("run_group", "run_group"),
        sa.select(RunGroup.group_id),
        _group_subjects(),
        _group_holders,
    ),
    GrantKind(
        "run_group_list",
        _list_rule,
        sa.select(RunGroup.group_id),
        _group_subjects(),
        _group_holders,
    ),
    GrantKind(
        "analysis",
        _read_kind_rule("analysis", "analysis"),
        sa.select(Analysis.analysis_id),
        _analysis_subjects(),
        _analysis_holders,
    ),
    GrantKind(
        "analysis_evidence",
        _read_kind_rule("analysis", "analysis_evidence"),
        sa.select(Analysis.analysis_id),
        _analysis_subjects(),
        _analysis_holders,
    ),
    GrantKind(
        "analyze_board",
        _read_kind_rule("analyze_board", "analyze_board"),
        _every_stored("board_id"),
        _stored_subjects("board_id"),
        _stored_holders("board_id"),
    ),
    GrantKind(
        "leaderboard_page",
        _page_rule,
        _every_stored("page_id"),
        _stored_subjects("page_id"),
        _stored_holders("page_id"),
    ),
    GrantKind(
        "improvement_issue",
        _read_kind_rule("improvement_issue", "improvement_issue"),
        sa.select(ImprovementIssue.issue_id),
        _issue_subjects(),
        _issue_holders,
    ),
    GrantKind(
        "campaign",
        _read_kind_rule("campaign", "campaign"),
        sa.select(Campaign.campaign_id),
        _campaign_subjects(),
        None,
    ),
)


async def active_principals(
    session: AsyncSession, among: Iterable[str] | None = None
) -> list[Principal]:
    """The accounts `/sync/authorize` would let in now, of *among* when given, with
    their capabilities."""
    only = () if among is None else (text_array(set(among)),)
    users = (
        await session.execute(
            sa.select(User.user_id, User.role).where(
                User.is_active.is_(True),
                ~tombstoned(User.user_id),
                *(User.user_id == sa.any_(named) for named in only),
            )
        )
    ).all()
    capabilities: dict[str, set[Capability]] = defaultdict(set)
    for user_id, capability in await session.execute(
        sa.select(UserCapability.user_id, UserCapability.capability).where(
            *(UserCapability.user_id == sa.any_(named) for named in only)
        )
    ):
        capabilities[user_id].add(capability)
    return [
        Principal(user_id=u, role=r, capabilities=frozenset(capabilities[u]))
        for u, r in users
    ]


def grantees_of(principal: Principal) -> tuple[str, ...]:
    """The grantees an account reads as: itself, every account, and its class."""
    return (principal.user_id, EVERYONE, ADMINS if principal.is_admin else MEMBERS)


async def sync_grantees(session: AsyncSession, principals: list[Principal]) -> None:
    """Make `zero_grantees` match the active accounts; a deactivated one loses all."""
    want = {(g, p.user_id) for p in principals for g in grantees_of(p)}
    have: set[tuple[str, str]] = {
        (g, u)
        for g, u in await session.execute(
            sa.select(ZeroGrantee.grantee, ZeroGrantee.user_id)
        )
    }
    gone = sorted(have - want)
    if gone:
        await session.execute(
            sa.delete(ZeroGrantee).where(
                in_arrays(
                    (ZeroGrantee.grantee, ZeroGrantee.user_id),
                    text_array(g for g, _ in gone),
                    text_array(u for _, u in gone),
                )
            )
        )
    if want - have:
        await session.execute(
            pg_insert(ZeroGrantee).on_conflict_do_nothing(),
            [{"grantee": g, "user_id": u} for g, u in sorted(want - have)],
        )


def _class_of(principal: Principal) -> str:
    """The class whose probe answers for *principal* when it holds nothing."""
    return ADMINS if principal.is_admin else MEMBERS


async def holdings(
    session: AsyncSession, kind: GrantKind, ids: set[UUID]
) -> list[tuple[Principal, set[UUID]]]:
    """Each active holder of *ids* with the ids it holds: the owners and sharers whose
    answer may differ from their class's probe."""
    if kind.holders is None or not ids:
        return []
    held: dict[str, set[UUID]] = defaultdict(set)
    for resource, user in await session.execute(sa.union(*kind.holders(ids))):
        if user is not None:
            held[user].add(UUID(str(resource)))
    return [(p, held[p.user_id]) for p in await active_principals(session, held)]


async def expected_grants(
    session: AsyncSession, kind: GrantKind, ids: set[UUID]
) -> set[tuple[str, UUID, bool]]:
    """The (grantee, id, allow) rows *kind*'s rule implies: each class's probe row, a
    holder's allow where it reads beyond its class, and its deny where it reads less."""
    # Review finding (a capability-bearing non-holder gets no row) stands: no read rule
    # branches on an account capability (only review actions check `principal.has`),
    # and one that did would show as missing in the account check, never as extra.
    probes = {
        cls: await kind.rule(session, probe, ids) for cls, probe in PROBES.items()
    }
    rows: set[tuple[str, UUID, bool]] = set()
    for resource in ids:
        members, admins = resource in probes[MEMBERS], resource in probes[ADMINS]
        if members and admins:
            rows.add((EVERYONE, resource, True))
        elif members:
            rows.add((MEMBERS, resource, True))
        elif admins:
            rows.add((ADMINS, resource, True))
    for principal, held in await holdings(session, kind, ids):
        own = await kind.rule(session, principal, held)
        cls = probes[_class_of(principal)]
        rows |= {(principal.user_id, r, True) for r in own - cls}
        # A stored page its holder reads live, seeing more than the page covers; a
        # missed deny serves them the common view, which shows less, never more.
        rows |= {(principal.user_id, r, False) for r in (held & cls) - own}
    return rows


def granted_to(user_id: str, kind: str) -> sa.Select[Any]:
    """The *kind* ids the grants let *user_id* read, as Zero's filter will decide it:
    an allow through one of its grantees and no deny of its own."""
    deny = aliased(ZeroReadGrant)
    return (
        sa.select(ZeroReadGrant.resource_id)
        .join(ZeroGrantee, ZeroGrantee.grantee == ZeroReadGrant.grantee)
        .where(
            ZeroGrantee.user_id == user_id,
            ZeroReadGrant.kind == kind,
            ZeroReadGrant.allow,
            ~sa.exists().where(
                deny.grantee == user_id,
                deny.kind == kind,
                deny.resource_id == ZeroReadGrant.resource_id,
                ~deny.allow,
            ),
        )
    )


async def regrant(session: AsyncSession, kind: GrantKind, ids: Iterable[UUID]) -> int:
    """Rewrite *kind*'s grants on *ids* to what its rule says now, writing only the
    difference; returns the rows inserted or deleted."""
    named = set(ids)
    want = {(g, str(r), a) for g, r, a in await expected_grants(session, kind, named)}
    have: set[tuple[str, str, bool]] = {
        (g, str(r), a)
        for g, r, a in await session.execute(
            sa.select(
                ZeroReadGrant.grantee, ZeroReadGrant.resource_id, ZeroReadGrant.allow
            ).where(
                ZeroReadGrant.kind == kind.kind,
                ZeroReadGrant.resource_id == sa.any_(uuid_array(named)),
            )
        )
    }
    gone, new = sorted(have - want), sorted(want - have)
    if gone:
        await session.execute(
            sa.delete(ZeroReadGrant).where(
                ZeroReadGrant.kind == kind.kind,
                in_arrays(
                    (ZeroReadGrant.grantee, ZeroReadGrant.resource_id),
                    text_array(g for g, _, _ in gone),
                    uuid_array(UUID(r) for _, r, _ in gone),
                ),
            )
        )
    if new:
        # A commit settling the same id may have written the row since this one read.
        upsert = pg_insert(ZeroReadGrant)
        await session.execute(
            upsert.on_conflict_do_update(
                index_elements=["grantee", "kind", "resource_id"],
                set_={"allow": upsert.excluded.allow},
            ),
            [
                {"grantee": g, "kind": kind.kind, "resource_id": r, "allow": a}
                for g, r, a in new
            ],
        )
    return len(gone) + len(new)


async def _reached(
    session: AsyncSession, kind: GrantKind, subjects: Mapping[str, set[str]]
) -> set[UUID]:
    """The ids of *kind* the dirty subjects reach, by its fanout rows."""
    ids: set[UUID] = set()
    for prefix, values in subjects.items():
        reach = kind.fanout.get(prefix)
        if reach is None:
            continue
        ids |= set(await session.scalars(reach([UUID(v) for v in values])))
    return ids


async def _held(
    session: AsyncSession, kind: GrantKind, ids: set[UUID] | None
) -> set[UUID]:
    """The ids among *ids* (all when None) that hold rows of *kind*, so a deleted row,
    which its own subject no longer reaches, has its rows rewritten away."""
    query = sa.select(ZeroReadGrant.resource_id).where(ZeroReadGrant.kind == kind.kind)
    if ids is not None:
        query = query.where(ZeroReadGrant.resource_id == sa.any_(uuid_array(ids)))
    return {UUID(str(r)) for r in await session.scalars(query.distinct())}


async def _held_by(
    session: AsyncSession, kind: GrantKind, users: set[str]
) -> set[UUID]:
    """The *kind* ids *users* hold: `expected_grants` writes an account's rows for its
    holdings alone, so an account change moves no other id."""
    if kind.holders is None:
        return set()
    held = sa.union(*kind.holders(kind.every)).subquery()
    found = sa.select(held.c[0]).where(held.c[1] == sa.any_(text_array(users)))
    return {UUID(str(r)) for r in await session.scalars(found)}


#: Subject prefixes naming accounts rather than resource ids.
ACCOUNT = frozenset({"user", "role", "all"})


async def settle(session: AsyncSession, subjects: Iterable[str]) -> int:
    """Bring every grant the dirty *subjects* reach up to date; an account or role
    change syncs grantees and regrants its holdings, and `all:` regrants everything."""
    grouped: dict[str, set[str]] = defaultdict(set)
    for subject in subjects:
        prefix, _, value = subject.partition(":")
        grouped[prefix].add(value)
    named = {UUID(v) for p, vs in grouped.items() if p not in ACCOUNT for v in vs}
    users = grouped["user"] | grouped["role"]
    if grouped.keys() & ACCOUNT:
        await sync_grantees(session, await active_principals(session))
    changed = 0
    for kind in GRANT_KINDS:
        if "all" in grouped:
            ids = set(await session.scalars(kind.every))
            ids |= await _held(session, kind, None)
        else:
            ids = await _reached(session, kind, grouped)
            ids |= await _held(session, kind, named) if named else set()
            if users:
                # An account that joins, leaves, returns or changes role moves its own
                # rows and those of the ids it holds.
                ids |= {
                    UUID(str(r))
                    for r in await session.scalars(
                        sa.select(ZeroReadGrant.resource_id).where(
                            ZeroReadGrant.kind == kind.kind,
                            ZeroReadGrant.grantee == sa.any_(text_array(users)),
                        )
                    )
                }
                ids |= await _held_by(session, kind, users)
        if ids:
            changed += await regrant(session, kind, ids)
    return changed


async def projection_drift(session: AsyncSession) -> dict[str, tuple[int, int]]:
    """Per kind, the stored rows the projector would not write now, and the rows it
    would write that are missing: probes and holders only, so flat in accounts."""
    found: dict[str, tuple[int, int]] = {}
    for kind in GRANT_KINDS:
        every = set(await session.scalars(kind.every))
        want = {
            (g, str(r), a) for g, r, a in await expected_grants(session, kind, every)
        }
        have = {
            (g, str(r), a)
            for g, r, a in await session.execute(
                sa.select(
                    ZeroReadGrant.grantee,
                    ZeroReadGrant.resource_id,
                    ZeroReadGrant.allow,
                ).where(ZeroReadGrant.kind == kind.kind)
            )
        }
        found[kind.kind] = (len(have - want), len(want - have))
    return found


@dataclass
class AccountCheck:
    """The per-account check's running totals: accounts done, the last one, and per
    kind the reads the grants admit that the rule refuses and those they miss."""

    accounts: int = 0
    last: str | None = None
    found: dict[str, list[int]] = field(default_factory=dict)


async def account_drift(
    sessions: async_sessionmaker[AsyncSession], check: AccountCheck | None = None
) -> AccountCheck:
    """Compare each active account's effective grants with the rule over every id, one
    transaction per account in id order after `check.last`, so a retry resumes."""
    check = check or AccountCheck()
    async with sessions() as session:
        accounts = sorted(p.user_id for p in await active_principals(session))
    for user_id in accounts:
        if check.last is not None and user_id <= check.last:
            continue
        async with sessions() as session, session.begin():
            found = await _check_account(session, user_id)
        # Totals and `last` move together, so a heartbeat never reports half an account.
        for kind, (extra, missing) in found.items():
            counts = check.found.setdefault(kind, [0, 0])
            counts[0] += extra
            counts[1] += missing
        check.accounts += 1
        check.last = user_id
    return check


async def _check_account(
    session: AsyncSession, user_id: str
) -> dict[str, tuple[int, int]]:
    """One account's (extra, missing) per kind; an account gone inactive since the
    listing has no rule answer to compare, so it adds nothing."""
    found: dict[str, tuple[int, int]] = {}
    for principal in await active_principals(session, [user_id]):
        for kind in GRANT_KINDS:
            granted = {
                UUID(str(r))
                for r in await session.scalars(granted_to(user_id, kind.kind))
            }
            every = set(await session.scalars(kind.every))
            allowed = await kind.rule(session, principal, every)
            found[kind.kind] = (len(granted - allowed), len(allowed - granted))
    return found


async def check_drift(sessions: async_sessionmaker[AsyncSession]) -> int:
    """The reconcile pass's read-only check that the stored rows are what the
    projector writes now; logs each kind's counts and returns their total."""
    async with sessions() as session, session.begin():
        found = await projection_drift(session)
    total = sum(extra + missing for extra, missing in found.values())
    log = logger.warning if total else logger.info
    log("zero grant drift: %s", {k: v for k, v in found.items()})
    return total


async def settle_own(session: AsyncSession) -> int:
    """Settle the subjects this transaction's writes queued, removing them."""
    # `before_commit` runs before the commit's own flush, so pending writes go first.
    await session.flush()
    if (
        await session.scalar(sa.select(sa.func.pg_current_xact_id_if_assigned()))
        is None
    ):
        return 0
    subjects = list(
        await session.scalars(
            sa.delete(ZeroGrantDirty)
            .where(
                ZeroGrantDirty.xid
                == sa.func.pg_current_xact_id_if_assigned().cast(sa.Text)
            )
            .returning(ZeroGrantDirty.subject)
        )
    )
    return await settle(session, subjects) if subjects else 0


def settle_on_commit(sync_session: Session) -> None:
    """`before_commit` listener: settle an async session's queued grant subjects in
    the transaction about to commit; a savepoint release fires it too and is skipped."""
    session = async_session(sync_session)
    if session is None or sync_session.in_nested_transaction():
        return
    # Review finding (a settle error aborts the write) stands: grants commit with their
    # write, so a revoke never lands while its stale allow stays readable until the
    # reconcile; the upsert in `regrant` removes the key race the review named.
    await_only(settle_own(session))


async def settle_queued(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Settle every queued subject; a drain that starts while another runs waits on the
    rows that one took, so it returns once all queued before it has committed."""
    async with sessions() as session, session.begin():
        left = list(
            await session.scalars(
                sa.delete(ZeroGrantDirty).returning(ZeroGrantDirty.subject)
            )
        )
        return await settle(session, left) if left else 0


async def reconcile(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Settle the subjects commits outside an async session left queued (the first
    pass after the migration drains `all:`, the backfill), then check for drift."""
    changed = await settle_queued(sessions)
    await check_drift(sessions)
    return changed
