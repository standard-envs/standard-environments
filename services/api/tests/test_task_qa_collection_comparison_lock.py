"""Collection comparisons retain draft identity locks through experiment storage."""

import asyncio
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from task_qa_prompt_concurrency_support import session as session
from test_plugin_runs_api import ADMIN
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api.db.tables.task_qa import TaskQaProposal
from ge_api.routers import task_qa_sessions as routes
from ge_api.services import task_qa_comparisons as comparisons
from ge_api.services.authoring import write_draft_file
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


async def test_collection_comparison_blocks_draft_writer_until_experiment_commit(
    client, session, bundle_storage, qa, isolated_engine, api_app, monkeypatch
):
    """A real authoring writer cannot advance a revision during collection reads."""
    row, context = qa
    selected = context["editable_paths"][0]
    turn, runtime, headers, read = await read_selected(client, session, row, selected)
    proposed = await client.post(
        runtime + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify the prompt",
                "changes": [
                    {
                        "path": selected,
                        "base_digest": read["digest"],
                        "content": "Inspect the evidence before answering.\n",
                    }
                ],
            },
        },
    )
    assert proposed.status_code == 200, proposed.text
    proposal_id = UUID(proposed.json()["proposal_id"])
    route = f"/task-qa/sessions/{row['session_id']}/proposals/{proposal_id}"
    approved = await client.post(route + "/approve", headers=as_user(ADMIN))
    assert approved.status_code == 200, approved.text
    await session.commit()
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    started, release = asyncio.Event(), asyncio.Event()
    original = comparisons._prompt_draft_revision
    frozen = {}

    async def pause(db, storage, task_id, draft_id, *, budget):
        """Pause after revision reads while the collection transaction stays open."""
        revision = await original(db, storage, task_id, draft_id, budget=budget)
        frozen.update(draft_id=draft_id, revision_id=revision)
        started.set()
        await release.wait()
        return revision

    monkeypatch.setattr(comparisons, "_prompt_draft_revision", pause)
    async with factory() as db:
        pending = asyncio.create_task(
            routes.experiment(
                UUID(row["session_id"]),
                proposal_id,
                principal,
                db,
                api_app.state.services,
                None,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with factory() as writer:
                await writer.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(sa.exc.DBAPIError) as refused:
                    await write_draft_file(
                        writer,
                        bundle_storage,
                        principal,
                        frozen["draft_id"],
                        "instruction.md",
                        "Concurrent instruction edit.\n",
                        expected_revision=frozen["revision_id"],
                    )
                assert refused.value.orig.sqlstate == "55P03"
                await writer.rollback()
            release.set()
            experiment = await asyncio.wait_for(pending, timeout=5)
            assert experiment["task_drafts"][context["task_ids"][0]][
                "expected_revision_id"
            ] == str(frozen["revision_id"])
            await db.commit()
            async with factory() as writer:
                saved = await write_draft_file(
                    writer,
                    bundle_storage,
                    principal,
                    frozen["draft_id"],
                    "instruction.md",
                    "Concurrent instruction edit.\n",
                    expected_revision=frozen["revision_id"],
                )
                assert saved.current_revision_id != frozen["revision_id"]
                await writer.commit()
            async with factory() as check:
                proposal = await check.get_one(TaskQaProposal, proposal_id)
                assert proposal.experiment == experiment
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
