"""Workspace HTTP errors preserve their contract without coupling route modules."""

import subprocess
import sys

import httpx
import pytest

from ge_api.services.prompt_workspaces import (
    WorkspaceInvalid,
    WorkspaceNotFound,
    WorkspaceRefused,
)
from ge_api.services.task_tree import (
    TaskTreeError,
    TaskTreeNotFound,
    TaskTreeUnavailable,
)
from ge_api.workspace_errors import workspace_error


@pytest.mark.parametrize("router", ["task_qa", "prompt_workspaces"])
def test_workspace_routers_load_without_each_other(router: str) -> None:
    """Either route surface loads even when the sibling route module is unavailable."""
    sibling = "prompt_workspaces" if router == "task_qa" else "task_qa"
    program = f'''
import importlib.abc
import sys

class UnavailableRouter(importlib.abc.MetaPathFinder):
    """Simulate a sibling route surface that is not installed."""

    def find_spec(self, fullname, path, target=None):
        """Refuse the sibling router while allowing shared API and service modules."""
        if fullname == "ge_api.routers.{sibling}":
            raise ImportError("sibling router unavailable")

sys.meta_path.insert(0, UnavailableRouter())
from ge_api.routers import {router}
assert {router}.router.routes
'''
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("error", "expected_status", "detail"),
    [
        (WorkspaceNotFound("unavailable"), 404, "unavailable"),
        (WorkspaceRefused("stale revision"), 409, "stale revision"),
        (WorkspaceInvalid("invalid path"), 422, "invalid path"),
        (TaskTreeNotFound("no visible task"), 404, "no visible task"),
        (TaskTreeUnavailable("unreadable manifest"), 409, "unreadable manifest"),
        (TaskTreeError("unreadable tree"), 409, "unreadable tree"),
        (httpx.ConnectError("private transport details"), 502, "GitHub did not answer"),
        (
            httpx.HTTPStatusError(
                "private response details",
                request=httpx.Request("GET", "https://example.invalid"),
                response=httpx.Response(403),
            ),
            502,
            "GitHub answered 403",
        ),
    ],
)
def test_workspace_errors_preserve_status_and_hide_transport_details(
    error: Exception, expected_status: int, detail: str
) -> None:
    """Domain refusals stay actionable; transport details stay private."""
    response = workspace_error(error)
    assert response.status_code == expected_status
    assert response.detail == detail
