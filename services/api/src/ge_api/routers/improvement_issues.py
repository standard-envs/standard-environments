"""Durable issues on a benchmark or dataset: list them, and set one aside."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import CurrentUser, DbSession
from ge_api.schemas import ImprovementIssueRead, IssueDismissal
from ge_api.services.improvement_issues import (
    IssueForbidden,
    IssueMissing,
    IssueScope,
    dismiss_issue,
    issue_read,
    readable_issues,
)

router = APIRouter(prefix="/improvement-issues", tags=["analyses"])


@router.get("", response_model=list[ImprovementIssueRead], summary="A scope's issues")
async def list_issues(
    principal: CurrentUser,
    session: DbSession,
    custom_benchmark_id: UUID | None = None,
    dataset_id: UUID | None = None,
) -> list[ImprovementIssueRead]:
    """The issues of one benchmark or dataset the caller may read."""
    # Review note (Codex, PR 1360): the whole list, since no cap goes in without a
    # measured reason, and production held 81 suggestions in all on 2026-11-01.
    if (custom_benchmark_id is None) == (dataset_id is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="name exactly one of custom_benchmark_id or dataset_id",
        )
    scope = IssueScope(custom_benchmark_id, dataset_id)
    return [
        issue_read(view) for view in await readable_issues(session, principal, scope)
    ]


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
        return issue_read(
            await dismiss_issue(session, principal, issue_id, body.reason)
        )
    except IssueMissing as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="issue not found"
        ) from exc
    except IssueForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the analysis's launcher or an admin may dismiss its issue",
        ) from exc
