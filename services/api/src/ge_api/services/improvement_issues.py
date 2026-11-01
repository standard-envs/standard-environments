"""Durable issues on a benchmark or dataset: what their readers see, what the next
analysis is handed, and how a reader sets one aside."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisTarget, IssueState
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    CompletedRound,
    ImprovementIssue,
    IssueVerdict,
    RunGroup,
    RunGroupJob,
)
from ge_api.schemas import ImprovementIssueRead, IssueVerdictRead
from ge_api.services.analyses import (
    AnalysisTargetSpec,
    analysis_facts,
    may_cancel,
)
from ge_core.ports.identity import Principal, Role

#: How the suggestion id the next analysis judges names its issue.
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
    """The one scope a target's runs sit in; None when they span several or none."""
    if round_id is not None:
        dataset = await session.scalar(
            sa.select(CompletedRound.dataset_id).where(
                CompletedRound.round_id == round_id
            )
        )
        return IssueScope(dataset_id=dataset) if dataset else None
    found = sa.select(RunGroup.custom_benchmark_id, RunGroup.dataset_id).distinct()
    if group_id is not None:
        found = found.where(RunGroup.group_id == group_id)
    else:
        found = found.join(
            RunGroupJob, RunGroupJob.group_id == RunGroup.group_id
        ).where(RunGroupJob.job_id.in_(job_ids))
    scopes = (await session.execute(found)).all()
    return IssueScope(*scopes[0]) if len(scopes) == 1 else None


@dataclass(frozen=True)
class VerdictView:
    """One verdict in an issue's trail."""

    analysis_id: UUID
    group_id: UUID | None
    verdict: str
    evidence: str
    configuration: str | None
    at: datetime | None


@dataclass(frozen=True)
class IssueView:
    """An issue with the verdicts this reader may read, oldest first."""

    issue: ImprovementIssue
    group_id: UUID | None
    may_dismiss: bool
    verdicts: tuple[VerdictView, ...]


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
        verdicts=[IssueVerdictRead(**asdict(found)) for found in view.verdicts],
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
    readable = (
        await analysis_facts(session, list(analyses.values()), principal)
    ).readable
    trail: dict[UUID, list[IssueVerdict]] = {}
    for row in found:
        if row.analysis_id in readable:
            trail.setdefault(row.issue_id, []).append(row)
    views = []
    for issue in issues:
        origin = analyses[issue.origin_analysis_id]
        if origin.analysis_id not in readable:
            continue
        verdicts = [
            VerdictView(
                row.analysis_id,
                analyses[row.analysis_id].group_id,
                row.verdict,
                row.evidence,
                row.configuration,
                analyses[row.analysis_id].ended_at,
            )
            for row in trail.get(issue.issue_id, [])
        ]
        verdicts.sort(key=lambda view: (view.at is None, view.at))
        views.append(
            IssueView(
                issue, origin.group_id, may_cancel(origin, principal), tuple(verdicts)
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
    readable = (
        await analysis_facts(session, list(analyses.values()), principal)
    ).readable
    return {issue_id for issue_id, origin in pairs if origin in readable}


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


def _listed(row: ImprovementIssue, reason: str | None) -> dict[str, Any]:
    """An issue as the analyst sees it in the do-not-raise list."""
    suggestion = row.suggestion
    return {
        "tasks": row.tasks,
        "where": suggestion.get("where"),
        "change": suggestion.get("change"),
        "reason": reason,
    }


async def _read_same_runs(
    session: AsyncSession,
    spec: AnalysisTargetSpec,
    origins: dict[UUID, Analysis],
) -> set[UUID]:
    """The analyses among *origins* that read the runs *spec* reads."""
    if spec.kind is AnalysisTarget.JOBS:
        return set(
            await session.scalars(
                sa.select(AnalysisJob.analysis_id).where(
                    AnalysisJob.analysis_id.in_(origins),
                    AnalysisJob.job_id.in_(spec.job_ids),
                )
            )
        )
    return {
        row.analysis_id
        for row in origins.values()
        if (spec.group_id is not None and row.group_id == spec.group_id)
        or (spec.round_id is not None and row.round_id == spec.round_id)
    }


async def issue_context(
    session: AsyncSession,
    principal: Principal,
    spec: AnalysisTargetSpec,
    *,
    previous_analysis_id: UUID | None,
    recommendations: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """What the next analysis is handed, in the `recommendations.json` shape: the issues
    to judge beside *recommendations*, and those it should not raise again, with why."""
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
    readable = (await analysis_facts(session, list(origins.values()), reader)).readable
    kept = [
        row
        for row in rows
        if row.origin_analysis_id in readable
        and not origins[row.origin_analysis_id].owner_only
    ]
    same_runs = await _read_same_runs(session, spec, origins)
    judged: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for row in kept:
        if row.state == IssueState.DISMISSED:
            held.append(_listed(row, row.dismissed_reason))
        elif row.origin_analysis_id in same_runs:
            held.append(_listed(row, SAME_RUNS))
        else:
            judged.append({**row.suggestion, "id": f"{ISSUE_PREFIX}{row.issue_id}"})
    if not judged and not held:
        return recommendations
    # An earlier report's suggestion that became an issue is judged once, as the issue.
    carried = {
        row.suggestion_id
        for row in kept
        if row.origin_analysis_id == previous_analysis_id
    }
    earlier = recommendations or {"schema": 1, "suggestions": []}
    return {
        **earlier,
        "suggestions": [
            *judged,
            *(
                item
                for item in earlier["suggestions"]
                if not (isinstance(item, dict) and item.get("id") in carried)
            ),
        ],
        "do_not_raise": held,
    }
