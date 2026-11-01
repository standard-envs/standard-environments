"""Durable issues on a benchmark or dataset: what their readers see, what the next
analysis is handed, and how a reader sets one aside."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    CompletedRound,
    ImprovementIssue,
    IssueVerdict,
    RunGroup,
    RunGroupJob,
    Trial,
)
from ge_api.schemas import (
    ComparisonVerdictRead,
    ImprovementIssueRead,
    IssueVerdictRead,
)
from ge_api.services.analyses import (
    AnalysisTargetSpec,
    analysis_facts,
    may_cancel,
)
from ge_api.services.comparison_verdict_reads import (
    measured_by_issue,
    measured_for_analysis,
)
from ge_core.ports.identity import Principal, Role

#: How a known issue's id, and a verdict on it, name the issue.
ISSUE_PREFIX = "issue:"
#: Reports that judge runs; a comparison or a refinement reads other analyses.
JUDGING_TARGETS = (AnalysisTarget.ROUND, AnalysisTarget.RUN_GROUP, AnalysisTarget.JOBS)
SAME_RUNS = "Raised from these same runs, so they cannot show whether it changed."


class IssueMissing(LookupError):
    """The issue does not exist, or the caller may not read it."""


class IssueForbidden(PermissionError):
    """The caller reads the issue but may not change it."""


@dataclass(frozen=True)
class IssueScope:
    """The benchmark or dataset an issue belongs to; exactly one is set."""

    custom_benchmark_id: UUID | None = None
    dataset_id: UUID | None = None

    def holds(self) -> sa.ColumnElement[bool]:
        """The issues of this scope."""
        if self.custom_benchmark_id is not None:
            return ImprovementIssue.custom_benchmark_id == self.custom_benchmark_id
        return ImprovementIssue.dataset_id == self.dataset_id


async def scope_of(
    session: AsyncSession,
    *,
    round_id: UUID | None = None,
    group_id: UUID | None = None,
    job_ids: Sequence[UUID] = (),
) -> IssueScope | None:
    """The one scope a target's runs sit in; None when they span several, or when any
    chosen job sits in none, since the report then speaks for runs outside it."""
    if round_id is not None:
        dataset = await session.scalar(
            sa.select(CompletedRound.dataset_id).where(
                CompletedRound.round_id == round_id
            )
        )
        return IssueScope(dataset_id=dataset) if dataset else None
    if group_id is not None:
        found = await session.execute(
            sa.select(RunGroup.custom_benchmark_id, RunGroup.dataset_id).where(
                RunGroup.group_id == group_id
            )
        )
        row = found.one_or_none()
        return IssueScope(*row) if row else None
    rows = await session.execute(
        sa.select(RunGroupJob.job_id, RunGroup.custom_benchmark_id, RunGroup.dataset_id)
        .join(RunGroup, RunGroup.group_id == RunGroupJob.group_id)
        .where(RunGroupJob.job_id.in_(job_ids))
    )
    scopes: dict[UUID, tuple[UUID | None, UUID | None]] = {
        job_id: (benchmark, dataset) for job_id, benchmark, dataset in rows
    }
    distinct = set(scopes.values())
    return (
        IssueScope(*distinct.pop())
        if len(distinct) == 1 and set(scopes) == set(job_ids)
        else None
    )


@dataclass(frozen=True)
class IssueView:
    """An issue with the verdicts this reader may read, oldest first."""

    issue: ImprovementIssue
    group_id: UUID | None
    may_dismiss: bool
    verdicts: tuple[IssueVerdictRead, ...]
    measured: tuple[ComparisonVerdictRead, ...] = ()


def issue_read(view: IssueView) -> ImprovementIssueRead:
    """What a reader sees of one issue."""
    issue = view.issue
    suggestion = issue.suggestion
    return ImprovementIssueRead(
        issue_id=issue.issue_id,
        state=issue.state,
        tasks=issue.tasks,
        where=suggestion.get("where"),
        change=suggestion.get("change"),
        expect=suggestion.get("expect"),
        configuration=suggestion.get("configuration"),
        origin_analysis_id=issue.origin_analysis_id,
        group_id=view.group_id,
        first_seen_at=issue.first_seen_at,
        last_seen_at=issue.last_seen_at,
        dismissed_reason=issue.dismissed_reason,
        dismissed_at=issue.dismissed_at,
        may_dismiss=view.may_dismiss,
        verdicts=list(view.verdicts),
        measured=list(view.measured),
    )


async def _analyses(session: AsyncSession, ids: Iterable[UUID]) -> dict[UUID, Analysis]:
    """The analyses named by *ids*, by id."""
    wanted = set(ids)
    if not wanted:
        return {}
    rows = await session.scalars(
        sa.select(Analysis).where(Analysis.analysis_id.in_(wanted))
    )
    return {row.analysis_id: row for row in rows}


async def _readable(
    session: AsyncSession, principal: Principal, analyses: Iterable[Analysis]
) -> set[UUID]:
    """The ids among *analyses* that *principal* reads."""
    return set((await analysis_facts(session, list(analyses), principal)).readable)


async def _views(
    session: AsyncSession, principal: Principal, issues: Sequence[ImprovementIssue]
) -> list[IssueView]:
    """The issues whose raising analysis *principal* reads, each with only the verdicts
    of analyses they read: a private report's rows reach nobody else."""
    if not issues:
        return []
    found = list(
        await session.scalars(
            sa.select(IssueVerdict).where(
                IssueVerdict.issue_id.in_([row.issue_id for row in issues])
            )
        )
    )
    analyses = await _analyses(
        session,
        [row.origin_analysis_id for row in issues] + [row.analysis_id for row in found],
    )
    readable = await _readable(session, principal, analyses.values())
    trail: dict[UUID, list[IssueVerdict]] = {}
    for row in found:
        if row.analysis_id in readable:
            trail.setdefault(row.issue_id, []).append(row)
    measured = await measured_by_issue(
        session, principal, [row.issue_id for row in issues]
    )
    views = []
    for issue in issues:
        origin = analyses[issue.origin_analysis_id]
        if origin.analysis_id not in readable:
            continue
        verdicts = [
            IssueVerdictRead(
                analysis_id=row.analysis_id,
                group_id=analyses[row.analysis_id].group_id,
                verdict=row.verdict,
                evidence=row.evidence,
                configuration=row.configuration,
                at=analyses[row.analysis_id].ended_at,
            )
            for row in trail.get(issue.issue_id, [])
        ]
        verdicts.sort(key=lambda found: found.at or datetime.max.replace(tzinfo=UTC))
        views.append(
            IssueView(
                issue,
                origin.group_id,
                may_cancel(origin, principal),
                tuple(verdicts),
                tuple(measured.get(issue.issue_id, ())),
            )
        )
    return views


async def readable_issues(
    session: AsyncSession, principal: Principal, scope: IssueScope
) -> list[IssueView]:
    """A scope's issues this reader may read, the most recently seen first."""
    rows = await session.scalars(
        sa.select(ImprovementIssue)
        .where(scope.holds())
        .order_by(ImprovementIssue.last_seen_at.desc(), ImprovementIssue.suggestion_id)
    )
    return await _views(session, principal, list(rows))


async def readable_issue(
    session: AsyncSession, principal: Principal, issue_id: UUID
) -> IssueView:
    """One issue, or `IssueMissing` when it is gone or not this reader's to read."""
    row = await session.get(ImprovementIssue, issue_id)
    views = await _views(session, principal, [row] if row else [])
    if not views:
        raise IssueMissing(str(issue_id))
    return views[0]


async def readable_issue_ids(
    session: AsyncSession, principal: Principal, ids: Iterable[UUID]
) -> set[UUID]:
    """Which of *ids* this reader may read, by the report that raised each."""
    pairs = (
        await session.execute(
            sa.select(
                ImprovementIssue.issue_id, ImprovementIssue.origin_analysis_id
            ).where(ImprovementIssue.issue_id.in_(set(ids)))
        )
    ).all()
    analyses = await _analyses(session, [origin for _, origin in pairs])
    readable = await _readable(session, principal, analyses.values())
    return {issue_id for issue_id, origin in pairs if origin in readable}


async def readable_issue_on(
    session: AsyncSession,
    principal: Principal,
    issue_id: UUID,
    *,
    custom_benchmark_id: UUID | None,
    dataset_id: UUID | None = None,
) -> bool:
    """Whether this reader reads the issue and it sits on exactly this benchmark or
    dataset, the test for naming an issue from a conversation or a launch."""
    issue = await session.get(ImprovementIssue, issue_id)
    if issue is None or (issue.custom_benchmark_id, issue.dataset_id) != (
        custom_benchmark_id,
        dataset_id,
    ):
        return False
    return issue_id in await readable_issue_ids(session, principal, [issue_id])


async def dismiss_issue(
    session: AsyncSession, principal: Principal, issue_id: UUID, reason: str
) -> IssueView:
    """Set an issue aside with *reason*: the launcher of the analysis that raised it, or
    an admin. Later analyses are told not to raise it again without new evidence."""
    view = await readable_issue(session, principal, issue_id)
    if not view.may_dismiss:
        raise IssueForbidden(str(issue_id))
    issue = view.issue
    issue.state = IssueState.DISMISSED
    issue.dismissed_reason = reason
    issue.dismissed_by = principal.user_id
    issue.dismissed_at = datetime.now(UTC)
    await session.flush()
    return view


def _staged(rows: Iterable[ComparisonVerdictRead]) -> list[dict[str, Any]]:
    """Measured verdicts as the analyst is handed them: the numbers to explain."""
    return [
        row.model_dump(
            mode="json",
            include={
                "group_id",
                "label",
                "verdict",
                "tasks",
                "delta",
                "ci_low",
                "ci_high",
                "mde",
            },
        )
        for row in rows
    ]


def _known(
    row: ImprovementIssue, measured: Iterable[ComparisonVerdictRead]
) -> dict[str, Any]:
    """An issue as the analyst sees it in the known list, to add to or skip."""
    return {
        **row.suggestion,
        "id": f"{ISSUE_PREFIX}{row.issue_id}",
        "state": str(row.state),
        **({"measured": rows} if (rows := _staged(measured)) else {}),
    }


def _listed(row: ImprovementIssue, reason: str | None) -> dict[str, Any]:
    """An issue as the analyst sees it in the do-not-raise list."""
    suggestion = row.suggestion
    return {
        "tasks": row.tasks,
        "where": suggestion.get("where"),
        "change": suggestion.get("change"),
        "reason": reason,
    }


async def _target_jobs(session: AsyncSession, spec: AnalysisTargetSpec) -> set[UUID]:
    """The jobs *spec* reads now, whichever way it names them."""
    if spec.kind is AnalysisTarget.JOBS:
        return set(spec.job_ids)
    found: sa.Select[Any]
    if spec.kind is AnalysisTarget.RUN_GROUP:
        found = sa.select(RunGroupJob.job_id).where(
            RunGroupJob.group_id == spec.group_id
        )
    else:
        members = sa.select(sa.func.unnest(CompletedRound.member_trial_ids)).where(
            CompletedRound.round_id == spec.round_id
        )
        found = sa.select(Trial.job_id).where(
            Trial.trial_id.in_(members), Trial.job_id.is_not(None)
        )
    return set(await session.scalars(found))


async def _read_same_runs(
    session: AsyncSession, spec: AnalysisTargetSpec, origins: Iterable[UUID]
) -> set[UUID]:
    """The analyses among *origins* whose report read every job *spec* reads, so a new
    job can show a change while the same jobs under another target cannot."""
    wanted = await _target_jobs(session, spec)
    read: dict[UUID, set[UUID]] = {}
    rows = await session.execute(
        sa.select(AnalysisAttempt.analysis_id, AnalysisAttempt.job_id)
        .distinct()
        .where(
            AnalysisAttempt.analysis_id.in_(origins),
            AnalysisAttempt.job_id.is_not(None),
        )
    )
    for analysis_id, job_id in rows:
        read.setdefault(analysis_id, set()).add(job_id)
    return {found for found, jobs in read.items() if wanted and wanted <= jobs}


async def issue_context(
    session: AsyncSession,
    principal: Principal,
    spec: AnalysisTargetSpec,
    *,
    previous_analysis_id: UUID | None,
    recommendations: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """What the next analysis is handed, in the `recommendations.json` shape: the issues
    it knows of beside *recommendations*, and those it should not raise again, with why.
    Only *recommendations*, which a person picked, are owed a verdict each."""
    if spec.kind not in JUDGING_TARGETS:
        return recommendations
    scope = await scope_of(
        session, round_id=spec.round_id, group_id=spec.group_id, job_ids=spec.job_ids
    )
    if scope is None:
        return recommendations
    rows = list(
        await session.scalars(
            sa.select(ImprovementIssue)
            .where(scope.holds())
            .order_by(ImprovementIssue.first_seen_at, ImprovementIssue.suggestion_id)
        )
    )
    origins = await _analyses(session, {row.origin_analysis_id for row in rows})
    # The new report can reach readers the old one did not, so what an admin may read
    # only as an admin stays out, and so does anything kept from every other reader.
    reader = principal.model_copy(update={"role": Role.CONTRIBUTOR})
    readable = await _readable(session, reader, origins.values())
    kept = [
        row
        for row in rows
        if row.origin_analysis_id in readable
        and not origins[row.origin_analysis_id].owner_only
    ]
    same_runs = await _read_same_runs(session, spec, list(origins))
    measured = await measured_by_issue(session, reader, [row.issue_id for row in kept])
    known: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    withheld: set[str] = set()
    picks: dict[str, list[dict[str, Any]]] = {}
    for row in kept:
        picked = row.origin_analysis_id == previous_analysis_id
        if picked and row.issue_id in measured:
            picks[row.suggestion_id] = _staged(measured[row.issue_id])
        if row.state == IssueState.DISMISSED or row.origin_analysis_id in same_runs:
            dismissed = row.state == IssueState.DISMISSED
            held.append(_listed(row, row.dismissed_reason if dismissed else SAME_RUNS))
            if picked:
                withheld.add(row.suggestion_id)
        elif not picked:
            known.append(_known(row, measured.get(row.issue_id, ())))
    launched = (
        _staged(await measured_for_analysis(session, reader, previous_analysis_id))
        if previous_analysis_id
        else []
    )
    if not known and not held and not picks and not launched:
        return recommendations
    earlier = recommendations or {"schema": 1, "suggestions": []}
    return {
        **earlier,
        "suggestions": [
            {**item, "measured": picks[item["id"]]}
            if isinstance(item, dict) and item.get("id") in picks
            else item
            for item in earlier["suggestions"]
            if not (isinstance(item, dict) and item.get("id") in withheld)
        ],
        "known_issues": known,
        "do_not_raise": held,
        **({"measured": launched} if launched else {}),
    }
