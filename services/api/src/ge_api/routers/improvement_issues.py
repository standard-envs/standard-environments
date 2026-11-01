"""Durable issues on a benchmark or dataset: their readers list them and set them aside."""

from __future__ import annotations

from dataclasses import asdict
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import CurrentUser, DbSession
from ge_api.schemas import (
    ImprovementIssueRead,
    IssueDismissal,
    IssueVerdictRead,
)
from ge_api.services.improvement_issues import (
    IssueForbidden,
    IssueMissing,
    IssueScope,
    IssueView,
    dismiss_issue,
    readable_issues,
)

router = APIRouter(prefix="/improvement-issues", tags=["analyses"])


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


@router.get("", response_model=list[ImprovementIssueRead], summary="A scope's issues")
async def list_issues(
    principal: CurrentUser,
    session: DbSession,
    custom_benchmark_id: UUID | None = None,
    dataset_id: UUID | None = None,
) -> list[ImprovementIssueRead]:
    """The issues of one benchmark or dataset the caller may read."""
    if (custom_benchmark_id is None) == (dataset_id is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="name exactly one of custom_benchmark_id or dataset_id",
        )
    scope = IssueScope(custom_benchmark_id, dataset_id)
    return [issue_read(view) for view in await readable_issues(session, principal, scope)]


@router.post(
    "/{issue_id}/dismiss",
    response_model=ImprovementIssueRead,
    summary="Set an issue aside, with the reason",
)
async def dismiss(
    principal: CurrentUser, session: DbSession, issue_id: UUID, body: IssueDismissal
) -> ImprovementIssueRead:
    """Dismiss one issue: the launcher of the analysis that raised it, or an admin."""
    try:
        return issue_read(await dismiss_issue(session, principal, issue_id, body.reason))
    except IssueMissing as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="issue not found"
        ) from exc
    except IssueForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the analysis's launcher or an admin may dismiss its issue",
        ) from exc
