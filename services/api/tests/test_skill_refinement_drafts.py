"""Reviewed candidates become drafts without evaluation or overwriting later edits."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import TEMPLATE, issue_on
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PLUGIN_FILES,
    REFERENCE,
    SECURITY,
    _put,
)
from test_skill_refinement_prompt_scope import prompt_refinement as prompt_refinement
from test_skill_refinement_prompt_scope import qa as qa
from test_skill_refinement_prompt_scope import repo as repo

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


async def test_a_refinement_carries_the_issue_its_conversation_names(
    client, session, prompt_refinement
):
    """Opened from an issue, a conversation hands it to each refinement it prepares."""
    benchmark, base, body = prompt_refinement
    issue = await issue_on(session, UUID(benchmark), ADMIN)
    await session.commit()
    current = (await client.get(base, headers=as_user(ADMIN))).json()
    opened = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark,
            "context": {
                "task_ids": current["context"]["task_ids"],
                "job_ids": current["context"]["job_ids"],
                "issue_id": str(issue.issue_id),
            },
        },
    )
    assert opened.status_code == 201, opened.text
    conversation = opened.json()

    prepared = await client.post(
        f"/task-qa/sessions/{conversation['session_id']}/refinements",
        headers=as_user(ADMIN),
        json={**body, "expected_context_revision": conversation["context_revision"]},
    )

    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    assert row.issue_id == issue.issue_id


async def test_apply_hands_its_issue_to_the_prompts_arms(client, session, candidate):
    """The workspace's arms send the issue, so the verdict lands on it."""
    benchmark, base, _, row = candidate
    issue = await _with_issue(session, row)
    assert (await apply(client, base, row)).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] == str(
        issue.issue_id
    )


async def test_applying_a_refinement_without_an_issue_replaces_the_earlier_one(
    client, session, candidate
):
    """One workspace, one origin: the newest Apply decides what its arms test."""
    benchmark, base, _, row = candidate
    await _with_issue(session, row)
    row.issue_id = None
    await session.commit()
    assert (await apply(client, base, row)).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] is None


async def test_discarding_the_last_skill_edit_forgets_the_issue(
    client, session, candidate
):
    """Edits typed after the applied ones are gone test something else."""
    benchmark, base, _, row = candidate
    await _with_issue(session, row)
    assert (await apply(client, base, row)).status_code == 200

    for path in (ORCHESTRATOR, REFERENCE, SECURITY):
        discarded = await client.delete(
            f"/custom-benchmarks/{benchmark}/prompts/files/{path}",
            headers=as_user(ADMIN),
        )
        assert discarded.status_code in (200, 204), discarded.text
    assert (
        await _put(client, benchmark, ORCHESTRATOR, b"Typed later\n")
    ).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] is None


async def test_saving_the_last_skill_back_to_committed_bytes_forgets_the_issue(
    client, session, candidate
):
    """A revert typed in the editor ends the applied edit just as Discard does."""
    benchmark, base, _, row = candidate
    await _with_issue(session, row)
    assert (await apply(client, base, row)).status_code == 200

    for path in (ORCHESTRATOR, REFERENCE, SECURITY):
        saved = await _put(client, benchmark, path, PLUGIN_FILES[path])
        assert saved.status_code == 200, saved.text
    assert (
        await _put(client, benchmark, ORCHESTRATOR, b"Typed later\n")
    ).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] is None


async def test_a_template_edit_left_behind_does_not_keep_the_issue(
    client, session, candidate
):
    """Templates never enter the arms, so only the skill edits hold the issue."""
    benchmark, base, _, row = candidate
    await _with_issue(session, row)
    assert (await apply(client, base, row)).status_code == 200
    assert (
        await _put(client, benchmark, TEMPLATE, b"Template kept\n")
    ).status_code == 200

    for path in (ORCHESTRATOR, REFERENCE, SECURITY):
        saved = await _put(client, benchmark, path, PLUGIN_FILES[path])
        assert saved.status_code == 200, saved.text
    assert (
        await _put(client, benchmark, ORCHESTRATOR, b"Typed later\n")
    ).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] is None


async def test_an_apply_that_restores_committed_bytes_leaves_no_issue_for_later_edits(
    client, session, bundle_storage, prompt_refinement
):
    """A candidate equal to the commit removes the last edit, ending the issue link."""
    benchmark, base, body = prompt_refinement
    draft = await _put(client, benchmark, ORCHESTRATOR, b"Existing user draft\n")
    assert draft.status_code == 200, draft.text
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    await _with_issue(session, row)
    baseline = await session.get(service.SkillOverlay, row.base_overlay_id)
    committed = PLUGIN_FILES[ORCHESTRATOR]
    blob = await bundle_storage.put_bytes(committed)
    overlay = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=len(committed))
            if entry.path == "review-orchestrator/SKILL.md"
            else entry
            for entry in await read_manifest(bundle_storage, baseline.manifest_digest)
        ],
        "Committed candidate",
    )
    row.candidate_overlay_id, row.status = overlay.overlay_id, "proposed"
    row.candidate = {"rationale": "Metadata is not the source of candidate bytes"}
    await session.commit()

    applied = await apply(client, base, row)
    assert applied.status_code == 200, applied.text
    assert (
        await _put(client, benchmark, ORCHESTRATOR, b"Typed later\n")
    ).status_code == 200

    assert (await _overlays(client, benchmark))["origin_issue_id"] is None


async def test_apply_saves_immutable_drafts_idempotently_and_reuses_them_next_loop(
    client, session, bundle_storage, candidate
):
    """No evaluation, activation or PR is needed; support and next baseline survive."""
    benchmark, base, body, row = candidate
    result = await apply(client, base, row)
    assert result.status_code == 200, result.text
    for path in (ORCHESTRATOR, SECURITY):
        assert (
            await contents(client, benchmark, path) == b"Immutable reviewed candidate\n"
        )
    assert await contents(client, benchmark, REFERENCE) == b"Existing user draft\n"
    await session.refresh(row)
    revision = row.feedback[-1]["prompt_snapshot"]["content_revision"]
    assert revision > row.target["prompt_snapshot"]["content_revision"]
    replay = await apply(client, base, row)
    assert replay.status_code == 200, replay.text
    await session.refresh(row)
    assert row.status == "proposed" and row.proposal_id is None
    assert len(row.feedback) == 1
    assert row.feedback[-1]["prompt_snapshot"]["content_revision"] == revision
    prepared = await client.post(
        base + "/refinements",
        headers=as_user(ADMIN),
        json={**body, "request_id": str(uuid4()), "parent_id": str(row.refinement_id)},
    )
    assert prepared.status_code == 200, prepared.text
    next_row = await session.get(
        SkillRefinement, UUID(prepared.json()["refinement_id"])
    )
    baseline = await session.get(service.SkillOverlay, next_row.base_overlay_id)
    overlay = await session.get(service.SkillOverlay, row.candidate_overlay_id)
    assert baseline.manifest_digest == overlay.manifest_digest
    assert next_row.feedback == row.feedback
    entries = await read_manifest(bundle_storage, baseline.manifest_digest)
    blob = await bundle_storage.put_bytes(b"Second reviewed candidate\n")
    second = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=26)
            if entry.path == "review-orchestrator/SKILL.md"
            else entry
            for entry in entries
        ],
        "Second iteration",
    )
    next_row.candidate_overlay_id, next_row.status = second.overlay_id, "proposed"
    await session.commit()
    applied = await apply(client, base, next_row)
    assert applied.status_code == 200, applied.text
    assert (
        await contents(client, benchmark, ORCHESTRATOR)
        == b"Second reviewed candidate\n"
    )
    assert await contents(client, benchmark, REFERENCE) == b"Existing user draft\n"


@pytest.mark.parametrize(
    "change", ["draft", "support", "picks", "import", "owner", "reverted"]
)
async def test_apply_refuses_stale_prompts_without_overwriting_any_file(
    client, session, candidate, change
):
    """Bytes, draft revision, import, roots and ownership all fence adoption."""
    benchmark, base, _, row = candidate
    if change in {"draft", "support", "reverted"}:
        path = REFERENCE if change == "support" else ORCHESTRATOR
        assert (
            await _put(client, benchmark, path, b"Later user draft\n")
        ).status_code == 200
        if change == "reverted":
            assert (
                await _put(client, benchmark, path, b"Existing user draft\n")
            ).status_code == 200
    elif change == "picks":
        response = await client.put(
            f"/custom-benchmarks/{benchmark}/prompts/picks",
            headers=as_user("dev-contributor"),
            json={"skills": [], "files": []},
        )
        assert response.status_code == 200, response.text
    elif change == "owner":
        benchmark_row = await session.get(CustomBenchmark, UUID(benchmark))
        benchmark_row.owner_id = ADMIN
        await session.commit()
    else:
        link = await session.get(RepoBenchmark, UUID(benchmark))
        old = await session.get(RepoImport, link.import_id)
        newer = RepoImport(
            source_id=old.source_id,
            commit_sha=old.commit_sha,
            manifest_path=old.manifest_path,
            state="done",
        )
        session.add(newer)
        await session.flush()
        link.import_id = newer.import_id
        await session.commit()
    result = await apply(client, base, row)
    assert result.status_code == 409, result.text
    assert "Prompts changed" in result.text
    await session.refresh(row)
    assert not row.feedback


async def test_retry_after_user_edit_cannot_overwrite_drafts(client, candidate):
    """A saved receipt grants replay only while the saved workspace is unchanged."""
    benchmark, base, _, row = candidate
    assert (await apply(client, base, row)).status_code == 200
    assert (
        await _put(client, benchmark, ORCHESTRATOR, b"Later user correction\n")
    ).status_code == 200
    result = await apply(client, base, row)
    assert result.status_code == 409, result.text
    assert await contents(client, benchmark, ORCHESTRATOR) == b"Later user correction\n"


@pytest.mark.parametrize("restore", ["save", "discard", "batch"])
async def test_removed_draft_row_still_invalidates_prepared_candidate(
    client, session, bundle_storage, candidate, restore
):
    """Editing then removing a previously absent draft cannot revive a stale review."""
    benchmark, base, _, row = candidate
    assert (
        await _put(client, benchmark, SECURITY, b"Temporary user edit\n")
    ).status_code == 200
    if restore == "discard":
        response = await client.delete(
            f"/custom-benchmarks/{benchmark}/prompts/files/{SECURITY}",
            headers=as_user(ADMIN),
        )
        assert response.status_code == 204, response.text
    elif restore == "batch":
        from ge_core.github_app import TreeEntry
        from ge_core.repo_manifest import Prompts

        current = await session.scalar(
            sa.select(PromptWorkspace).where(
                PromptWorkspace.benchmark_id == UUID(benchmark)
            )
        )
        repo = workspace.RepoPrompts(
            "token",
            [
                TreeEntry(
                    path=SECURITY,
                    mode="100644",
                    kind="blob",
                    sha=workspace._blob_sha(PLUGIN_FILES[SECURITY]),
                    size=len(PLUGIN_FILES[SECURITY]),
                )
            ],
            Prompts(files=[SECURITY]),
        )
        await workspace.save_prompt_files(
            session, bundle_storage, current, repo, {SECURITY: PLUGIN_FILES[SECURITY]}
        )
        await session.commit()
    else:
        response = await _put(client, benchmark, SECURITY, PLUGIN_FILES[SECURITY])
        assert response.status_code == 200, response.text
    assert await contents(client, benchmark, SECURITY) == PLUGIN_FILES[SECURITY]
    result = await apply(client, base, row)
    assert result.status_code == 409, result.text
    assert "Prompts changed" in result.text
    assert await contents(client, benchmark, ORCHESTRATOR) == b"Existing user draft\n"
    await session.refresh(row)
    assert not row.feedback


async def test_oversized_unicode_candidate_cannot_write_drafts(
    client, session, bundle_storage, candidate, monkeypatch
):
    """Retained candidate reads enforce the byte cap before reaching the save."""
    benchmark, base, _, row = candidate
    overlay = await session.get(service.SkillOverlay, row.candidate_overlay_id)
    entries = await read_manifest(bundle_storage, overlay.manifest_digest)
    data = ("😀" * 600_000).encode()
    blob = await bundle_storage.put_bytes(data)
    oversized = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=len(data))
            if entry.path == "review-security/SKILL.md"
            else entry
            for entry in entries
        ],
        "Oversized Unicode candidate",
    )
    row.candidate_overlay_id = oversized.overlay_id
    await session.commit()
    save = AsyncMock(side_effect=AssertionError("oversized candidate reached save"))
    monkeypatch.setattr(workspace, "save_prompt_files", save)
    before = {
        path: await contents(client, benchmark, path)
        for path in (ORCHESTRATOR, SECURITY, REFERENCE)
    }
    result = await apply(client, base, row)
    assert result.status_code == 409, result.text
    # Task tree errors map through workspace_error, so the refusal names file and cap.
    assert "review-security/SKILL.md exceeds 2 MiB" in result.text
    save.assert_not_awaited()
    for path, data in before.items():
        assert await contents(client, benchmark, path) == data
    await session.refresh(row)
    assert not row.feedback


@pytest.mark.parametrize("historical_baseline", [False, True])
async def test_draft_handoff_uses_saved_baselines_and_refuses_historical_private_ones(
    client, session, candidate, historical_baseline
):
    """Only a retained historical private baseline requires a reset before handoff."""
    benchmark, base, body, active = candidate
    active.status = "active"
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=active.target["key"],
            refinement_id=active.refinement_id,
            history=[],
        )
    )
    await session.commit()
    prepared = await client.post(
        base + "/refinements",
        headers=as_user(ADMIN),
        json={**body, "request_id": str(uuid4())},
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    row.status, row.candidate_overlay_id = "proposed", active.candidate_overlay_id
    if historical_baseline:
        row.base_overlay_id = active.candidate_overlay_id
    await session.commit()
    before = {
        path: await contents(client, benchmark, path)
        for path in (ORCHESTRATOR, SECURITY, REFERENCE)
    }
    current = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    revision = current.content_revision
    result = await apply(client, base, row)
    if not historical_baseline:
        assert result.status_code == 200, result.text
        for path in (ORCHESTRATOR, SECURITY):
            assert (
                await contents(client, benchmark, path)
                == b"Immutable reviewed candidate\n"
            )
        assert await contents(client, benchmark, REFERENCE) == before[REFERENCE]
        await session.refresh(row)
        assert row.feedback[-1]["decision"] == "apply_draft"
        await session.refresh(current)
        assert current.content_revision > revision
        return
    assert result.status_code == 409, result.text
    assert "Reset the private skill default" in result.text
    for path, data in before.items():
        assert await contents(client, benchmark, path) == data
    await session.refresh(row)
    assert not row.feedback
    await session.refresh(current)
    assert current.content_revision == revision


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


async def test_failure_after_batch_save_rolls_back_every_draft(
    client, session, candidate, monkeypatch
):
    """A refusal after the bulk write rolls back every file and the receipt."""
    benchmark, base, _, row = candidate
    before = {
        path: await contents(client, benchmark, path)
        for path in (ORCHESTRATOR, SECURITY, REFERENCE)
    }
    current = await session.scalar(
        sa.select(PromptWorkspace).where(
            PromptWorkspace.benchmark_id == UUID(benchmark)
        )
    )
    revision = current.content_revision
    save = workspace.save_prompt_files

    async def refuse_after_save(*args, **kwargs):
        """Write the real batch before refusing the rest of the transaction."""
        await save(*args, **kwargs)
        raise workspace.WorkspaceInvalid("Batch refused")

    monkeypatch.setattr(workspace, "save_prompt_files", refuse_after_save)
    result = await apply(client, base, row)
    assert result.status_code == 422, result.text
    for path, data in before.items():
        assert await contents(client, benchmark, path) == data
    await session.refresh(row)
    assert not row.feedback
    await session.refresh(current)
    assert current.content_revision == revision


async def test_apply_requires_reviewed_overlay_and_only_selected_changes(
    client, session, bundle_storage, candidate
):
    """A stale review or candidate support-file change cannot write Prompts."""
    benchmark, base, _, row = candidate
    assert (
        await apply(client, base, row, reviewed_candidate_overlay_id=str(uuid4()))
    ).status_code == 409
    overlay = await session.get(service.SkillOverlay, row.candidate_overlay_id)
    entries = await read_manifest(bundle_storage, overlay.manifest_digest)
    blob = await bundle_storage.put_bytes(b"Unselected support change\n")
    forged = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=26)
            if entry.path.endswith("checklist.md")
            else entry
            for entry in entries
        ],
        "Invalid support changes",
    )
    row.candidate_overlay_id = forged.overlay_id
    await session.commit()
    result = await apply(client, base, row)
    assert result.status_code == 409, result.text
    assert "editable files" in result.text
    assert await contents(client, benchmark, ORCHESTRATOR) == b"Existing user draft\n"


async def test_apply_reuses_repository_validation_and_batches_edits(
    client, session, candidate, monkeypatch
):
    """A multi-file handoff opens GitHub a fixed number of times and writes once."""
    from sqlalchemy import event

    _, base, _, row = candidate
    open_repo = workspace.open_repo
    opens = 0
    inserts = []

    async def counted(*args, **kwargs):
        """Count repository reads during application only."""
        nonlocal opens
        opens += 1
        return await open_repo(*args, **kwargs)

    def capture(connection, cursor, statement, parameters, context, executemany):
        """Retain prompt edit insert statements from the real transaction."""
        if statement.startswith("INSERT INTO prompt_workspace_files"):
            inserts.append(statement)

    monkeypatch.setattr(workspace, "open_repo", counted)
    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        response = await apply(client, base, row)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert response.status_code == 200, response.text
    assert opens == 3
    assert len(inserts) == 1
