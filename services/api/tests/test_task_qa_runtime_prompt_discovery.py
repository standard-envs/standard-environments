"""Runtime prompt tools detach GitHub reads and recheck their lease before writes."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import (
    saved_prompt_view as saved_prompt_view,
)
from task_qa_prompt_concurrency_support import session as session
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import ORCHESTRATOR, PLUGIN_FILES, _put
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import message, runtime
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api import prompt_listing_limits
from ge_api.analysis_targets import PluginLaunch
from ge_api.db.tables import PluginSettings, RepoBenchmark, RepoSource
from ge_api.db.tables.task_qa import TaskQaProposal, TaskQaSession, TaskQaTurn
from ge_api.prompt_workspace_schemas import PromptPicks
from ge_api.routers import task_qa as routes
from ge_api.services import prompt_workspaces as workspace
from ge_api.services import task_qa_prompt_reads
from ge_api.services.task_qa import digest
from ge_api.settings import get_api_settings
from ge_api.task_qa_schemas import QaPropose, QaToolCall
from ge_api.testing import as_user


@pytest.fixture
async def active_prompt_turn(client, session, saved_prompt_view):
    """Start a persisted repository turn with the production runtime capability."""
    benchmark, row, _, principal = saved_prompt_view
    turn, _ = await message(client, row)
    route, headers = await runtime(session, row)
    response = await client.post(route + "/next", headers=headers)
    assert response.status_code == 200, response.text
    await session.commit()
    return benchmark, UUID(row["session_id"]), UUID(turn["turn_id"]), principal


def tool_call(turn_id, name):
    """Construct valid arguments without reading a prompt through another tool."""
    arguments = {}
    if name == "read_prompt":
        arguments = {"path": ORCHESTRATOR}
    elif name == "prepare_proposal":
        arguments = {
            "request_id": str(uuid4()),
            "rationale": "Clarify the selected prompt",
            "changes": [
                {
                    "path": ORCHESTRATOR,
                    "base_digest": digest(PLUGIN_FILES[ORCHESTRATOR]),
                    "content": "# Inspect the current diff carefully.\n",
                }
            ],
        }
    return QaToolCall(turn_id=turn_id, name=name, arguments=arguments)


@pytest.mark.parametrize("name", ["prompts", "read_prompt", "prepare_proposal"])
async def test_runtime_prompt_github_reads_have_no_transaction(
    isolated_engine, bundle_storage, api_app, active_prompt_turn, monkeypatch, name
):
    """Repository metadata and skill blobs never retain runtime or source locks."""
    _, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    transport = api_app.state.github_app._client._transport
    original, transactions = transport.handler, []
    validate, parsed = QaPropose.model_validate, []

    def validate_proposal(value, **kwargs):
        """Count candidate parsing across detached preparation and execution."""
        parsed.append(value)
        return validate(value, **kwargs)

    monkeypatch.setattr(QaPropose, "model_validate", validate_proposal)
    async with factory() as db:

        def observed(request):
            """Inspect the real request session at every GitHub transport call."""
            transactions.append((request.url.path, db.in_transaction()))
            assert prompt_listing_limits._listings_in_flight.get("dev-admin") == 1
            return original(request)

        monkeypatch.setattr(transport, "handler", observed)
        result = await routes.runtime_tool(
            session_id,
            1,
            tool_call(turn_id, name),
            db,
            api_app.state.services,
            get_api_settings(),
            api_app.state.github_app,
            "private-capability",
        )
        await db.commit()
        if name == "prompts":
            current = await db.get_one(TaskQaTurn, turn_id)
            assert {item["path"] for item in result} == set(
                current.context["editable_paths"]
            )
            assert [item["path"] for item in result] == [ORCHESTRATOR]
        else:
            assert result
        if name == "prepare_proposal":
            assert len(parsed) == 1
        assert transactions and not any(active for _, active in transactions), (
            transactions
        )


@pytest.mark.parametrize("name", ["prompts", "read_prompt", "prepare_proposal"])
@pytest.mark.parametrize(
    "change",
    [
        "set",
        "clear",
        "stop",
        "generation",
        "owner",
        "scope",
        "import",
        "disabled",
        "source",
        "edit",
    ],
)
async def test_runtime_prompt_rechecks_changes_during_github(
    isolated_engine,
    bundle_storage,
    api_app,
    active_prompt_turn,
    monkeypatch,
    name,
    change,
):
    """Concurrent source and conversation mutations commit before the tool refuses."""
    benchmark, session_id, turn_id, principal = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    async with factory() as setup:
        source = await workspace.prepare_repo_read(setup, principal, benchmark)
        await setup.commit()
        prepared = await workspace.fetch_repo_read(source, github)
        if change == "clear":
            await workspace.set_picks(
                setup,
                bundle_storage,
                principal,
                benchmark,
                github,
                PromptPicks(skills=[ORCHESTRATOR.rsplit("/", 1)[0]], files=[]),
                prepared=prepared,
            )
            await setup.commit()
    started, release = asyncio.Event(), asyncio.Event()
    transport = github._client._transport
    original = transport.handler

    async def paused(request):
        """Leave the actual remote request pending while another connection writes."""
        if not started.is_set():
            started.set()
            await release.wait()
        return original(request)

    monkeypatch.setattr(transport, "handler", paused)
    async with factory() as db:
        pending = asyncio.create_task(
            routes.runtime_tool(
                session_id,
                1,
                tool_call(turn_id, name),
                db,
                api_app.state.services,
                get_api_settings(),
                github,
                "private-capability",
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                current = await writer.get_one(TaskQaSession, session_id)
                if change == "set":
                    await workspace.set_picks(
                        writer,
                        bundle_storage,
                        principal,
                        benchmark,
                        github,
                        PromptPicks(skills=[], files=[]),
                        prepared=prepared,
                    )
                elif change == "clear":
                    await workspace.clear_picks(writer, principal, benchmark)
                elif change == "stop":
                    await writer.refresh(current, with_for_update=True)
                    turn = await writer.get_one(TaskQaTurn, turn_id)
                    turn.interrupt_requested = True
                elif change == "generation":
                    await writer.refresh(current, with_for_update=True)
                    current.generation += 1
                elif change == "owner":
                    current.owner_id = "dev-lab"
                elif change == "scope":
                    current.context = {**current.context, "editable_paths": []}
                elif change == "import":
                    link = await writer.get_one(RepoBenchmark, benchmark)
                    link.import_id = None
                elif change == "disabled":
                    settings = await writer.get_one(PluginSettings, "task-qa")
                    settings.launch = PluginLaunch.OFF
                elif change == "source":
                    link = await writer.get_one(RepoBenchmark, benchmark)
                    changed_source = await writer.get_one(RepoSource, link.source_id)
                    changed_source.github_repo_id += 1
                else:
                    base = await workspace.load_base(writer, principal, benchmark)
                    repo = await workspace.open_repo(
                        writer, base, github, principal, prepared=prepared
                    )
                    await workspace.save_prompt_file(
                        writer,
                        bundle_storage,
                        principal,
                        github,
                        benchmark,
                        ORCHESTRATOR,
                        b"# Latest manual edit.\n",
                        prepared=repo,
                    )
                await writer.commit()
            release.set()
            if change == "edit" and name != "prepare_proposal":
                result = await asyncio.wait_for(pending, timeout=5)
                if name == "read_prompt":
                    assert result["content"] == "# Latest manual edit.\n"
                await db.commit()
            else:
                with pytest.raises((HTTPException, workspace.WorkspaceRefused)):
                    await asyncio.wait_for(pending, timeout=5)
                await db.rollback()
            async with factory() as check:
                assert (
                    await check.scalar(
                        sa.select(sa.func.count()).select_from(TaskQaProposal)
                    )
                    == 0
                )
                turn = await check.get_one(TaskQaTurn, turn_id)
                assert bool(turn.evidence) == (
                    change == "edit" and name == "read_prompt"
                )
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("name", ["prompts", "read_prompt", "prepare_proposal"])
async def test_runtime_prompt_accepts_authorized_canonical_rename(
    isolated_engine, bundle_storage, api_app, active_prompt_turn, name
):
    """A validated canonical rename survives prepared listing and content reads."""
    benchmark, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        link = await db.get_one(RepoBenchmark, benchmark)
        source = await db.get_one(RepoSource, link.source_id)
        canonical = source.full_name
        source.full_name = "acme/previous-name"
        await db.commit()
        result = await routes.runtime_tool(
            session_id,
            1,
            tool_call(turn_id, name),
            db,
            api_app.state.services,
            get_api_settings(),
            api_app.state.github_app,
            "private-capability",
        )
        await db.commit()
        assert result
        await db.refresh(source)
        assert source.full_name == canonical


@pytest.mark.parametrize("name", ["prompts", "read_prompt", "prepare_proposal"])
async def test_runtime_source_revalidation_returns_workspace_conflict(
    client, isolated_engine, active_prompt_turn, monkeypatch, name
):
    """A source change immediately before tool binding retains HTTP 409."""
    from ge_api.services import task_qa_proposals

    benchmark, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    binding, release = asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.prompt_tool

    async def pause_before_binding(*args, **kwargs):
        """Pause source binding while another transaction changes its identity."""
        binding.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(task_qa_proposals, "prompt_tool", pause_before_binding)
    pending = asyncio.create_task(
        client.post(
            f"/task-qa/runtime/{session_id}/1/tools",
            headers={"X-QA-Capability": "private-capability"},
            json=tool_call(turn_id, name).model_dump(mode="json"),
        )
    )
    try:
        await asyncio.wait_for(binding.wait(), timeout=5)
        async with factory() as writer:
            await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
            link = await writer.get_one(RepoBenchmark, benchmark)
            source = await writer.get_one(RepoSource, link.source_id)
            source.github_repo_id += 1
            await writer.commit()
        release.set()
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 409, response.text
        assert "Repository source or import changed" in response.json()["detail"]
        async with factory() as check:
            turn = await check.get_one(TaskQaTurn, turn_id)
            assert turn.evidence == []
            assert (
                await check.scalar(
                    sa.select(sa.func.count()).select_from(TaskQaProposal)
                )
                == 0
            )
    finally:
        release.set()
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("collection", [False, True])
@pytest.mark.parametrize("scope", ["user", "process"])
@pytest.mark.parametrize(
    "operation", ["prompts", "read_prompt", "prepare_proposal", "approve"]
)
async def test_local_prompt_operations_ignore_repository_listing_admission(
    client, session, qa, monkeypatch, collection, scope, operation
):
    """Repository listing saturation cannot disable local task tools or approvals."""
    from test_task_qa_prompt_sources import read_selected

    row, context = qa
    if collection:
        from test_custom_benchmarks_api import _create

        from ge_api.db.tables import CustomBenchmarkTask, Task

        benchmark = await _create(client, user=ADMIN)
        benchmark_id = UUID(benchmark["benchmark_id"])
        task = await session.get_one(Task, UUID(context["task_ids"][0]))
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        stored = await session.get_one(TaskQaSession, UUID(row["session_id"]))
        stored.benchmark_id = benchmark_id
        await session.commit()
    path = context["editable_paths"][0]
    turn, route, headers, value = await read_selected(client, session, row, path)
    proposal = {
        "turn_id": turn["turn_id"],
        "name": "prepare_proposal",
        "arguments": {
            "request_id": str(uuid4()),
            "rationale": "Clarify local output",
            "changes": [
                {
                    "path": path,
                    "base_digest": value["digest"],
                    "content": "Return a checked JSON result.\n",
                }
            ],
        },
    }
    if operation == "approve":
        candidate = await client.post(route + "/tools", headers=headers, json=proposal)
        assert candidate.status_code == 200, candidate.text
    held = (
        {ADMIN: prompt_listing_limits.MAX_LISTINGS_PER_USER}
        if scope == "user"
        else {
            "other-a": prompt_listing_limits.MAX_LISTINGS_PER_USER,
            "other-b": prompt_listing_limits.MAX_LISTINGS_PER_USER,
        }
    )
    monkeypatch.setattr(prompt_listing_limits, "_listings_in_flight", held)
    if operation == "approve":
        response = await client.post(
            f"/task-qa/sessions/{row['session_id']}/proposals/{candidate.json()['proposal_id']}/approve",
            headers=as_user(ADMIN),
        )
    else:
        body = (
            proposal
            if operation == "prepare_proposal"
            else {
                "turn_id": turn["turn_id"],
                "name": operation,
                "arguments": {"path": path} if operation == "read_prompt" else {},
            }
        )
        response = await client.post(route + "/tools", headers=headers, json=body)
    assert response.status_code == 200, response.text
    if operation == "approve":
        assert response.json()["status"] == "approved"


@pytest.mark.parametrize("name", ["prompts", "read_prompt"])
@pytest.mark.parametrize("change", ["stop", "generation", "scope"])
async def test_runtime_prompt_discards_metadata_after_final_fence_refusal(
    isolated_engine, api_app, active_prompt_turn, monkeypatch, name, change
):
    """Post-read invalidation cannot commit the source rename staged by that read."""
    from ge_api.services import task_qa_proposals

    benchmark, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    previous_name = "acme/previous-name"
    async with factory() as setup:
        link = await setup.get_one(RepoBenchmark, benchmark)
        source_id = link.source_id
        source = await setup.get_one(RepoSource, source_id)
        source.full_name = previous_name
        await setup.commit()
    staged, release = asyncio.Event(), asyncio.Event()
    original = task_qa_proposals.prompt_tool

    async def pause_after_read(*args, **kwargs):
        """Hold flushed metadata while another connection invalidates the read."""
        result = await original(*args, **kwargs)
        staged.set()
        await release.wait()
        return result

    monkeypatch.setattr(task_qa_proposals, "prompt_tool", pause_after_read)
    async with factory() as db:
        pending = asyncio.create_task(
            routes.runtime_tool(
                session_id,
                1,
                tool_call(turn_id, name),
                db,
                api_app.state.services,
                get_api_settings(),
                api_app.state.github_app,
                "private-capability",
            )
        )
        try:
            await asyncio.wait_for(staged.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '500ms'"))
                current = await writer.get_one(
                    TaskQaSession, session_id, with_for_update=True
                )
                if change == "stop":
                    turn = await writer.get_one(TaskQaTurn, turn_id)
                    turn.interrupt_requested = True
                elif change == "generation":
                    current.generation += 1
                else:
                    current.context = {**current.context, "editable_paths": []}
                await writer.commit()
            release.set()
            with pytest.raises(HTTPException) as refused:
                await asyncio.wait_for(pending, timeout=5)
            assert refused.value.status_code == (401 if change == "generation" else 409)
            await db.rollback()
            async with factory() as check:
                source = await check.get_one(RepoSource, source_id)
                turn = await check.get_one(TaskQaTurn, turn_id)
                assert source.full_name == previous_name
                assert turn.evidence == []
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_concurrent_prompt_reads_merge_evidence_under_the_session_lock(
    client, isolated_engine, api_app, active_prompt_turn, monkeypatch
):
    """Two retained snapshots survive final merges serialized by the broker's lock."""
    benchmark, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    first_locked, second_fencing, release_first = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    broker = routes.broker_session
    locks = []
    async with factory() as first_db, factory() as second_db:

        async def observed(db, *args, **kwargs):
            """Hold the first final fence until the second requests its lock."""
            locked = kwargs.get("lock", True)
            if db is second_db and locked:
                second_fencing.set()
            row = await broker(db, *args, **kwargs)
            if locked:
                locks.append(db)
                if db is first_db:
                    first_locked.set()
                    await release_first.wait()
            return row

        async def read(db):
            """Commit one real prompt snapshot and its final evidence merge."""
            result = await routes.runtime_tool(
                session_id,
                1,
                tool_call(turn_id, "read_prompt"),
                db,
                api_app.state.services,
                get_api_settings(),
                api_app.state.github_app,
                "private-capability",
            )
            await db.commit()
            return result

        monkeypatch.setattr(routes, "broker_session", observed)
        first = asyncio.create_task(read(first_db))
        second = None
        try:
            await asyncio.wait_for(first_locked.wait(), timeout=5)
            changed = await _put(
                client, str(benchmark), ORCHESTRATOR, b"# Concurrent prompt version.\n"
            )
            assert changed.status_code == 200, changed.text
            second = asyncio.create_task(read(second_db))
            await asyncio.wait_for(second_fencing.wait(), timeout=5)
            assert locks == [first_db]
            release_first.set()
            before, after = await asyncio.wait_for(
                asyncio.gather(first, second), timeout=5
            )
            assert before["content"] == PLUGIN_FILES[ORCHESTRATOR].decode()
            assert after["content"] == "# Concurrent prompt version.\n"
            assert locks == [first_db, second_db]
            async with factory() as check:
                current = await check.get_one(TaskQaTurn, turn_id)
                assert {source["source_id"] for source in current.evidence} == {
                    before["source"]["source_id"],
                    after["source"]["source_id"],
                }
        finally:
            release_first.set()
            pending = [task for task in (first, second) if task is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def test_prompt_read_and_proposal_keep_one_lock_order(
    isolated_engine, bundle_storage, api_app, active_prompt_turn, monkeypatch
):
    """A proposal and read-result fence cannot invert session/source locks."""
    _, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    prepared, read_fencing, proposal_locked = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    start_proposal, finish_read = asyncio.Event(), asyncio.Event()
    original_prepare = task_qa_prompt_reads.prepare_prompt_inputs
    original_broker = routes.broker_session
    async with factory() as read_db, factory() as proposal_db:

        async def preflight(db, *args, **kwargs):
            """Hold the proposal after detached reads and before session admission."""
            result = await original_prepare(db, *args, **kwargs)
            if db is proposal_db:
                prepared.set()
                await start_proposal.wait()
            return result

        async def broker(db, *args, **kwargs):
            """Order the read-result fence after proposal session-lock acquisition."""
            if db is read_db and kwargs.get("lock", True):
                read_fencing.set()
                await finish_read.wait()
            result = await original_broker(db, *args, **kwargs)
            if db is proposal_db and kwargs.get("lock", True):
                proposal_locked.set()
            return result

        async def call(db, name):
            """Commit the production tool result on its own real connection."""
            result = await routes.runtime_tool(
                session_id,
                1,
                tool_call(turn_id, name),
                db,
                api_app.state.services,
                get_api_settings(),
                api_app.state.github_app,
                "private-capability",
            )
            await db.commit()
            return result

        monkeypatch.setattr(task_qa_prompt_reads, "prepare_prompt_inputs", preflight)
        monkeypatch.setattr(routes, "broker_session", broker)
        proposing = asyncio.create_task(call(proposal_db, "prepare_proposal"))
        reading = None
        try:
            await asyncio.wait_for(prepared.wait(), timeout=5)
            reading = asyncio.create_task(call(read_db, "read_prompt"))
            await asyncio.wait_for(read_fencing.wait(), timeout=5)
            start_proposal.set()
            await asyncio.wait_for(proposal_locked.wait(), timeout=5)
            finish_read.set()
            proposal, read = await asyncio.wait_for(
                asyncio.gather(proposing, reading), timeout=5
            )
            assert proposal["status"] == "proposed"
            assert read["content"] == PLUGIN_FILES[ORCHESTRATOR].decode()
        finally:
            start_proposal.set()
            finish_read.set()
            pending = [task for task in (proposing, reading) if task is not None]
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize(
    "change", ["none", "payload", "owner", "lease", "source", "missing"]
)
async def test_saved_proposal_retry_needs_no_blob_but_rechecks_current_fences(
    isolated_engine, bundle_storage, api_app, active_prompt_turn, monkeypatch, change
):
    """Saved retries tolerate blob loss and retain current request fences."""
    import httpx

    benchmark, session_id, turn_id, _ = active_prompt_turn
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    github = api_app.state.github_app
    body = tool_call(turn_id, "prepare_proposal")

    async def invoke(db):
        """Use the same runtime route and capability for both calls."""
        return await routes.runtime_tool(
            session_id,
            1,
            body,
            db,
            api_app.state.services,
            get_api_settings(),
            github,
            "private-capability",
        )

    async with factory() as db:
        first = await invoke(db)
        await db.commit()
    transport = github._client._transport
    original, blob_calls = transport.handler, []

    def unavailable_blob(request):
        """Allow repository discovery while its saved base cannot be fetched."""
        if "/git/blobs/" in request.url.path:
            blob_calls.append(request.url.path)
            return httpx.Response(503, json={"message": "Blob temporarily unavailable"})
        return original(request)

    monkeypatch.setattr(transport, "handler", unavailable_blob)
    prepare = task_qa_prompt_reads.prepare_prompt_inputs

    async def change_after_detached_reads(*args, **kwargs):
        """Commit a mutation after preflight and before runtime revalidation."""
        inputs = await prepare(*args, **kwargs)
        async with factory() as writer:
            if change == "owner":
                row = await writer.get_one(TaskQaSession, session_id)
                row.owner_id = "dev-lab"
            elif change == "lease":
                row = await writer.get_one(TaskQaSession, session_id)
                row.generation += 1
            elif change == "source":
                link = await writer.get_one(RepoBenchmark, benchmark)
                source = await writer.get_one(RepoSource, link.source_id)
                source.github_repo_id += 1
            elif change == "missing":
                await writer.execute(
                    sa.delete(TaskQaProposal).where(
                        TaskQaProposal.proposal_id == UUID(first["proposal_id"])
                    )
                )
            await writer.commit()
        return inputs

    monkeypatch.setattr(
        task_qa_prompt_reads, "prepare_prompt_inputs", change_after_detached_reads
    )
    if change == "payload":
        body.arguments["rationale"] = "A different rationale under the same request ID"
    async with factory() as db:
        if change == "none":
            retried = await invoke(db)
            assert retried == {
                "proposal_id": first["proposal_id"],
                "status": first["status"],
            }
            await db.commit()
        else:
            with pytest.raises((HTTPException, workspace.WorkspaceRefused)) as error:
                await invoke(db)
            if change == "payload":
                assert isinstance(error.value, HTTPException)
                assert error.value.status_code == 409
            elif change == "source":
                assert isinstance(error.value, workspace.WorkspaceRefused)
                assert "source or import changed" in str(error.value)
            elif change == "owner":
                assert error.value.status_code == 403
            elif change == "lease":
                assert error.value.status_code == 401
            else:
                assert isinstance(error.value, workspace.WorkspaceRefused)
                assert "Prepared prompt base is unavailable" in str(error.value)
            await db.rollback()
    assert blob_calls == []
    async with factory() as check:
        assert await check.scalar(
            sa.select(sa.func.count()).select_from(TaskQaProposal)
        ) == (0 if change == "missing" else 1)
