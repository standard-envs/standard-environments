"""Reviewed candidates become drafts without evaluation or overwriting later edits."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import TEMPLATE, issue_on
from plugin_runs_api_support import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    REFERENCE,
    SECURITY,
    _put,
)
from skill_refinement_prompt_scope_support import prompt_refinement as prompt_refinement
from skill_refinement_prompt_scope_support import qa as qa
from skill_refinement_prompt_scope_support import repo as repo

from ge_api.db.tables import (
    CustomBenchmark,
    PromptWorkspace,
    RepoBenchmark,
    RepoImport,
)
from ge_api.db.tables.skill_refinements import SkillActivation, SkillRefinement
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import skill_refinement as service
from ge_api.services.task_tree import read_manifest
from ge_api.testing import as_user


@pytest.fixture
async def candidate(client, session, bundle_storage, prompt_refinement):
    """A frozen two-file candidate, with existing user drafts and retained support."""
    benchmark, base, body = prompt_refinement
    for path in (ORCHESTRATOR, REFERENCE):
        assert (
            await _put(client, benchmark, path, b"Existing user draft\n")
        ).status_code == 200
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    baseline = await session.get(service.SkillOverlay, row.base_overlay_id)
    entries = await read_manifest(bundle_storage, baseline.manifest_digest)
    blob = await bundle_storage.put_bytes(b"Immutable reviewed candidate\n")
    overlay = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=29)
            if entry.path in row.target["paths"]
            else entry
            for entry in entries
        ],
        "Retained candidate",
    )
    row.candidate_overlay_id, row.status = overlay.overlay_id, "proposed"
    row.candidate = {"rationale": "Metadata is not the source of candidate bytes"}
    await session.commit()
    return benchmark, base, body, row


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


async def _with_issue(session, row):
    """Name an issue on *row*'s benchmark as the refinement's own, as a conversation
    opened from it would have."""
    issue = await issue_on(session, UUID(row.target["benchmark_id"]), ADMIN)
    row.issue_id = issue.issue_id
    await session.commit()
    return issue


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
    from ge_core.github_app import TreeEntry
    from ge_core.repo_manifest import Prompts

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






