"""Shared HTTP translation for prompt workspace and Task QA failures."""

import httpx
from fastapi import HTTPException, status

from ge_api.services.prompt_discovery import BlobTooLarge
from ge_api.services.prompt_workspaces import (
    WorkspaceInvalid,
    WorkspaceNotFound,
    WorkspaceRefused,
)
from ge_api.services.task_tree import TaskTreeError, TaskTreeNotFound

WORKSPACE_FAILURES = (
    WorkspaceNotFound,
    WorkspaceRefused,
    WorkspaceInvalid,
    # TaskTreeUnavailable inherits this, including QA admission's missing bundles.
    TaskTreeError,
    httpx.HTTPError,
)


def workspace_error(exc: Exception) -> HTTPException:
    """Maps a workspace error to its HTTP status: 404, 409, 413, 422, else 502."""
    if isinstance(exc, (WorkspaceNotFound, TaskTreeNotFound)):
        return HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, BlobTooLarge):
        return HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, detail="Prompt exceeds 2 MiB"
        )
    if isinstance(exc, (WorkspaceRefused, TaskTreeError)):
        return HTTPException(status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, WorkspaceInvalid):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))
    answered = (
        f"GitHub answered {exc.response.status_code}"
        if isinstance(exc, httpx.HTTPStatusError)
        else "GitHub did not answer"
    )
    return HTTPException(status.HTTP_502_BAD_GATEWAY, detail=answered)
