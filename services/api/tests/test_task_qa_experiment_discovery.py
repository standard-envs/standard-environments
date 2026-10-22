"""Comparison preparation detaches repository reads before its existing overlay flow."""

import asyncio
from copy import deepcopy
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import saved_prompt_view as saved_prompt_view
from task_qa_prompt_concurrency_support import session as session
from test_plugin_runs_api import ADMIN
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_approval_discovery import approval_candidate as approval_candidate

from ge_api.db.tables import PromptWorkspace, RepoBenchmark, RepoSource
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession
from ge_api.prompt_workspace_schemas import PromptPicks
from ge_api.routers import task_qa_sessions as routes
from ge_api.schemas import RunGroupComparisonSubmitRequest
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.task_qa_proposals import validate_experiment
from ge_api.testing import as_user


@pytest.fixture
async def approved_prompt(client, session, approval_candidate):
    """Apply a real repository candidate before requesting comparison metadata."""
    benchmark, row, _, principal, proposal_id = approval_candidate
    response = await client.post(
        f"/task-qa/sessions/{row['session_id']}/proposals/{proposal_id}/approve",
        headers=as_user(ADMIN),
    )
    assert response.status_code == 200, response.text
    await session.commit()
    return benchmark, UUID(row["session_id"]), proposal_id, principal


@pytest.mark.parametrize("phase", ["discovery", "overlay"])
@pytest.mark.parametrize("change", [None, "picks", "scope", "import"])
async def test_experiment_remote_reads_release_locks_and_revalidate(
    isolated_engine,
    bundle_storage,
    api_app,
    approved_prompt,
    monkeypatch,
    change,
    phase,
):
    """Comparison GitHub reads allow committed edits and reject stale preparation."""
    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    started, release = asyncio.Event(), asyncio.Event()
    github = api_app.state.github_app
    transport = github._client._transport
    original, transactions = transport.handler, []
    overlay_started = False
    overlay_completed = False
    original_build = workspace.build_overlays
    original_lock = workspace.lock_source

    async def build(*args, **kwargs):
        """Identify the existing overlay stream independently from detached bases."""
        nonlocal overlay_started, overlay_completed
        overlay_started = True
        result = await original_build(*args, **kwargs)
        overlay_completed = True
        return result

    monkeypatch.setattr(workspace, "build_overlays", build)
    async with factory() as db:

        async def source_lock(session, benchmark_id, *, shared=False):
            """Final admission must not retain the overlay's workspace cache lock."""
            if session is db and overlay_completed:
                async with factory() as observer:
                    await observer.scalar(
                        sa.select(PromptWorkspace)
                        .where(PromptWorkspace.benchmark_id == benchmark_id)
                        .with_for_update(nowait=True)
                    )
            await original_lock(session, benchmark_id, shared=shared)

        monkeypatch.setattr(workspace, "lock_source", source_lock)

        async def paused(request):
            """Inspect real requests and pause before the concurrent mutation."""
            transactions.append((request.url.path, db.in_transaction()))
            async with factory() as observer:
                available = await observer.scalar(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"
                    ),
                    {"scope": f"prompt-source:{benchmark}"},
                )
                assert available, request.url.path
                await observer.get(
                    TaskQaSession, session_id, with_for_update={"nowait": True}
                )
            if not started.is_set() and (phase == "discovery" or overlay_started):
                started.set()
                await release.wait()
            return original(request)

        monkeypatch.setattr(transport, "handler", paused)
        pending = asyncio.create_task(
            routes.experiment(
                session_id,
                proposal_id,
                principal,
                db,
                api_app.state.services,
                github,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            if change is not None:
                async with factory() as writer:
                    await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                    if change == "picks":
                        await workspace.clear_picks(writer, principal, benchmark)
                        # Explicit empty roots differ from the initial default source.
                        base = await workspace.load_base(writer, principal, benchmark)
                        current = await workspace.synchronize_workspace(
                            writer, bundle_storage, principal, base, create=True
                        )
                        assert current is not None
                        current.picked_skills, current.picked_files = [], []
                    elif change == "scope":
                        row = await writer.get_one(TaskQaSession, session_id)
                        await writer.refresh(row, with_for_update=True)
                        row.context = {**row.context, "editable_paths": []}
                    else:
                        link = await writer.get_one(RepoBenchmark, benchmark)
                        link.import_id = None
                    await writer.commit()
            release.set()
            if change is None:
                result = await asyncio.wait_for(pending, timeout=5)
                await db.commit()
                assert result["edited_overlay_id"]
                assert transactions and not any(
                    active for path, active in transactions if "/git/blobs/" not in path
                ), transactions
            else:
                with pytest.raises((HTTPException, workspace.WorkspaceRefused)):
                    await asyncio.wait_for(pending, timeout=5)
                await db.rollback()
                async with factory() as check:
                    proposal = await check.get_one(TaskQaProposal, proposal_id)
                    assert proposal.experiment == {}
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_experiment_accepts_authorized_canonical_rename(
    isolated_engine, bundle_storage, api_app, approved_prompt
):
    """Repeated prepared repository reads retain the first validated canonical bind."""
    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        link = await db.get_one(RepoBenchmark, benchmark)
        source = await db.get_one(RepoSource, link.source_id)
        canonical = source.full_name
        source.full_name = "acme/previous-name"
        await db.commit()
        result = await routes.experiment(
            session_id,
            proposal_id,
            principal,
            db,
            api_app.state.services,
            api_app.state.github_app,
        )
        await db.commit()
        assert result["edited_overlay_id"]
        await db.refresh(source)
        assert source.full_name == canonical


async def test_cached_experiment_retry_does_not_fetch_github(
    isolated_engine, api_app, approved_prompt, monkeypatch
):
    """An accepted comparison retry returns its immutable metadata with GitHub down."""
    _, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        args = (
            session_id,
            proposal_id,
            principal,
            db,
            api_app.state.services,
            api_app.state.github_app,
        )
        result = await routes.experiment(*args)
        await db.commit()

        def unavailable(request):
            """Any network request would make the existing retry depend on GitHub."""
            pytest.fail(request.url.path)

        monkeypatch.setattr(
            api_app.state.github_app._client._transport, "handler", unavailable
        )
        assert await routes.experiment(*args) == result


@pytest.mark.parametrize("change", [None, "owner", "picks"])
async def test_concurrent_experiment_preserves_committed_winner(
    isolated_engine, api_app, approved_prompt, monkeypatch, change
):
    """A detached preparation preserves the winner only after fresh authorization."""
    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    services = api_app.state.services
    started, release = asyncio.Event(), asyncio.Event()
    original_build = workspace.build_overlays
    async with factory() as first:
        frozen = None

        async def build(db, *args, **kwargs):
            """Pause the first real build after its overlay stream releases locks."""
            nonlocal frozen
            result = await original_build(db, *args, **kwargs)
            if db is first:
                frozen = result
                started.set()
                await release.wait()
            return result

        monkeypatch.setattr(workspace, "build_overlays", build)
        pending = asyncio.create_task(
            routes.experiment(
                session_id, proposal_id, principal, first, services, github
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as winner_db:
                winner = await asyncio.wait_for(
                    routes.experiment(
                        session_id, proposal_id, principal, winner_db, services, github
                    ),
                    timeout=5,
                )
                await winner_db.commit()
                assert frozen is not None
                assert str(frozen.edited_overlay_id) != winner["edited_overlay_id"]
                arm = {"agents": ["nop"], "sandbox": {"provider": "docker"}}
                request = RunGroupComparisonSubmitRequest.model_validate(
                    {
                        "custom_benchmark_id": str(benchmark),
                        "idempotency_key": "winning-qa-comparison",
                        "selection": {
                            "mode": "subset",
                            "task_ids": winner["task_ids"],
                        },
                        "runs": [
                            {**arm, "skill_overlay_id": winner["committed_overlay_id"]},
                            {
                                **arm,
                                "skill_overlay_id": winner["edited_overlay_id"],
                                "task_drafts": winner["task_drafts"],
                            },
                        ],
                    }
                )
                proposal = await validate_experiment(
                    winner_db, principal, proposal_id, request
                )
                winner = deepcopy(proposal.experiment)
                await winner_db.commit()
            if change is not None:
                async with factory() as writer:
                    await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                    if change == "owner":
                        row = await writer.get_one(TaskQaSession, session_id)
                        row.owner_id = "dev-lab"
                    else:
                        source = await workspace.prepare_repo_read(
                            writer, principal, benchmark
                        )
                        await writer.commit()
                        prepared = await workspace.fetch_repo_read(source, github)
                        await workspace.set_picks(
                            writer,
                            services.storage,
                            principal,
                            benchmark,
                            github,
                            PromptPicks(skills=[], files=[]),
                            prepared=prepared,
                        )
                    await writer.commit()
            release.set()
            if change is None:
                assert await asyncio.wait_for(pending, timeout=5) == winner
                await first.commit()
            else:
                with pytest.raises(HTTPException) as exc:
                    await asyncio.wait_for(pending, timeout=5)
                assert exc.value.status_code == (404 if change == "owner" else 409)
                await first.rollback()
            async with factory() as check:
                proposal = await check.get_one(TaskQaProposal, proposal_id)
                assert proposal.experiment == winner
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("changed_kind", ["skill", "prior_skill"])
async def test_experiment_diffs_match_frozen_arms_after_concurrent_edit(
    isolated_engine, bundle_storage, api_app, approved_prompt, monkeypatch, changed_kind
):
    """A committed edit after overlay streaming cannot replace the frozen diff."""
    from test_prompt_workspaces_api import ORCHESTRATOR, REFERENCE, _overlay_files

    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    original_build = workspace.build_overlays
    frozen = b"# Inspect the current diff carefully.\n"
    concurrent = b"# Concurrent edit after the frozen arms.\n"
    async with factory() as db:
        path = {
            "skill": ORCHESTRATOR,
            "prior_skill": REFERENCE,
        }[changed_kind]
        proposal = await db.get_one(TaskQaProposal, proposal_id)
        changes = list(proposal.changes)
        if changed_kind != "skill":
            await workspace.save_prompt_file(
                db, bundle_storage, principal, github, benchmark, path, frozen
            )
        await db.commit()

        async def build(*args, **kwargs):
            """Commit a real writer after the overlay has released its snapshot lock."""
            result = await original_build(*args, **kwargs)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                await workspace.save_prompt_file(
                    writer,
                    bundle_storage,
                    principal,
                    github,
                    benchmark,
                    path,
                    concurrent,
                )
                await writer.commit()
            return result

        monkeypatch.setattr(workspace, "build_overlays", build)
        result = await routes.experiment(
            session_id, proposal_id, principal, db, api_app.state.services, github
        )
        await db.commit()
        await db.refresh(proposal)
        assert proposal.status == "approved" and proposal.changes == changes
        arm = await _overlay_files(bundle_storage, db, result["edited_overlay_id"])
        assert arm[path.removeprefix("src/plugin/skills/")] == frozen
        displayed = next(
            item["diff"] for item in result["prompt_diffs"] if item["path"] == path
        )
        assert "+" + frozen.decode().strip() in displayed
        assert concurrent.decode().strip() not in displayed
        chunks = await workspace.read_prompt_file(
            db, bundle_storage, principal, github, benchmark, path
        )
        assert b"".join([chunk async for chunk in chunks]) == concurrent


@pytest.mark.parametrize("writer_kind", ["prompts", "authoring"])
async def test_experiment_rejects_task_draft_changed_during_overlay_build(
    isolated_engine, bundle_storage, api_app, approved_prompt, monkeypatch, writer_kind
):
    """A changed task draft refuses caching and permits a fresh comparison retry."""
    from ge_api.services.authoring import get_draft, write_draft_file

    benchmark, session_id, proposal_id, principal = approved_prompt
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    services = api_app.state.services
    async with factory() as setup:
        listing, _ = await workspace.discover_prompts(
            setup, bundle_storage, principal, benchmark, github
        )
        task = listing.tasks[0]
        path = task.instruction_paths[0]
        saved = await workspace.save_prompt_file(
            setup,
            bundle_storage,
            principal,
            github,
            benchmark,
            path,
            b"# Instruction before overlay streaming.\n",
        )
        assert saved.draft_id is not None
        draft_id = saved.draft_id
        await setup.commit()

    original_build = workspace.build_overlays
    current_revision = None

    async def build(*args, **kwargs):
        """Commit a normal draft edit after the real build releases its locks."""
        nonlocal current_revision
        result = await original_build(*args, **kwargs)
        async with factory() as writer:
            await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            if writer_kind == "prompts":
                await workspace.save_prompt_file(
                    writer,
                    bundle_storage,
                    principal,
                    github,
                    benchmark,
                    path,
                    b"# Instruction changed during overlay streaming.\n",
                )
            else:
                draft = await get_draft(writer, principal, draft_id)
                await write_draft_file(
                    writer,
                    bundle_storage,
                    principal,
                    draft_id,
                    path.removeprefix(task.folder + "/"),
                    "# Instruction changed during overlay streaming.\n",
                    expected_revision=draft.current_revision_id,
                )
            draft = await get_draft(writer, principal, draft_id)
            current_revision = draft.current_revision_id
            await writer.commit()
        return result

    monkeypatch.setattr(workspace, "build_overlays", build)
    async with factory() as first:
        with pytest.raises(HTTPException) as exc:
            await routes.experiment(
                session_id, proposal_id, principal, first, services, github
            )
        assert exc.value.status_code == 409
        assert "Task draft changed" in exc.value.detail
        await first.rollback()
    async with factory() as check:
        proposal = await check.get_one(TaskQaProposal, proposal_id)
        assert proposal.status == "approved" and proposal.experiment == {}

    monkeypatch.setattr(workspace, "build_overlays", original_build)
    async with factory() as retry:
        result = await routes.experiment(
            session_id, proposal_id, principal, retry, services, github
        )
        await retry.commit()
        assert current_revision is not None
        assert result["task_drafts"][str(task.task_id)] == {
            "draft_id": str(draft_id),
            "expected_revision_id": str(current_revision),
        }
        assert any(
            "+# Instruction changed during overlay streaming." in item["diff"]
            for item in result["prompt_diffs"]
        )
