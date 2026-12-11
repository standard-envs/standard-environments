"""Reviewed candidates become drafts without evaluation or overwriting later edits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from plugin_runs_api_support import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    SECURITY,
)

from ge_api.db.tables import (
    PromptWorkspace,
)
from ge_api.services import prompt_workspaces as workspace
from ge_api.testing import as_user


async def apply(client, base, row, **overrides):
    """Confirm the exact reviewed immutable overlay through the authenticated API."""
    return await client.post(
        base + f"/refinements/{row.refinement_id}/decision",
        headers=as_user(ADMIN),
        json={
            "decision": "apply_draft",
            "reason": "Reviewed the full diff",
            "reviewed_candidate_overlay_id": str(row.candidate_overlay_id),
            **overrides,
        },
    )


async def contents(client, benchmark, path):
    """Read the user-visible Prompts draft bytes."""
    response = await client.get(
        f"/custom-benchmarks/{benchmark}/prompts/files/{path}", headers=as_user(ADMIN)
    )
    assert response.status_code == 200, response.text
    return response.content


async def _overlays(client, benchmark):
    """Build the arms a Prompts comparison would run."""
    built = await client.post(
        f"/custom-benchmarks/{benchmark}/prompts/overlays", headers=as_user(ADMIN)
    )
    assert built.status_code == 200, built.text
    return built.json()


@pytest.mark.parametrize("boundary", ["single", "batch"])
async def test_prompt_save_caps_encoded_bytes_before_any_write(monkeypatch, boundary):
    """Every service caller obeys the byte cap before any file or database write."""
    from ge_cli_core.repo_manifest import Prompts
    from ge_core.github_app import TreeEntry

    data = ("é" * (workspace.MAX_FILE_BYTES // 2 + 1)).encode()
    db, storage = AsyncMock(), AsyncMock()
    storage.put_bytes.return_value = SimpleNamespace(digest="sha256:" + "a" * 64)
    load_base = AsyncMock(side_effect=AssertionError("read before validation"))
    monkeypatch.setattr(workspace, "load_base", load_base)
    with pytest.raises(workspace.WorkspaceInvalid, match="at most"):
        if boundary == "single":
            await workspace.save_prompt_file(
                db, storage, AsyncMock(), AsyncMock(), uuid4(), SECURITY, data
            )
        else:
            repo = workspace.RepoPrompts(
                "token",
                [
                    TreeEntry(
                        path=path, mode="100644", kind="blob", sha="a" * 40, size=1
                    )
                    for path in (ORCHESTRATOR, SECURITY)
                ],
                Prompts(files=[ORCHESTRATOR, SECURITY]),
            )
            await workspace.save_prompt_files(
                db,
                storage,
                PromptWorkspace(workspace_id=uuid4(), benchmark_id=uuid4()),
                repo,
                {ORCHESTRATOR: b"Small first file", SECURITY: data},
            )
    storage.put_bytes.assert_not_awaited()
    db.execute.assert_not_awaited()
    load_base.assert_not_awaited()
