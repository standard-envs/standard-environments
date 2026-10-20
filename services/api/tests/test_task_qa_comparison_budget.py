"""Comparison discovery and follow-up reads share one immutable manifest cache."""

from collections import Counter
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from prompt_workspace_helpers import _linked, _listing, _put
from test_plugin_runs_api import ADMIN
from test_prompt_discovery import _task_configs
from test_prompt_workspaces_api import _view
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401
from test_task_qa_prompt_sources import read_selected

from ge_api import prompt_listing_limits as limits
from ge_api.db.tables import DraftRevision, Task, TaskDraft
from ge_api.db.tables.task_qa import TaskQaProposal
from ge_api.services.authoring import create_or_resume_draft, write_draft_file
from ge_api.services.task_qa_prompt_reads import prepare_prompt_inputs
from ge_api.testing import as_user
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    ("lane", "exceeds_budget", "edit_other_tasks"),
    [
        ("repository", False, True),
        ("repository", True, True),
        ("collection", False, True),
        ("collection", True, True),
        ("collection", False, False),
    ],
)
async def test_comparison_reuses_discovery_and_bounds_new_revision_reads(
    client,
    session,
    bundle_storage,
    qa,
    repo,
    monkeypatch,
    lane,
    exceeds_budget,
    edit_other_tasks,
):
    """Cache repeated reads and charge fresh revisions to the original allowance."""
    benchmark, _ = await _linked(client, repo)
    listing = await _listing(client, benchmark, ADMIN)
    assert listing.status_code == 200, listing.text
    tasks = listing.json()["tasks"]
    assert len(tasks) >= 2
    selected = (
        tasks[0]["instruction_paths"][0]
        if lane == "repository"
        else f"{tasks[0]['task_id']}/instruction.md"
    )
    if lane == "repository":
        view = await _view(client, benchmark, {"open_paths": [selected]}, ADMIN)
        assert view.status_code == 200, view.text
        body = {"benchmark_id": benchmark}
    else:
        body = {
            "context": {
                "task_ids": [task["task_id"] for task in tasks],
                "editable_paths": [selected],
            }
        }
    response = await client.post("/task-qa/sessions", headers=as_user(ADMIN), json=body)
    assert response.status_code == 201, response.text
    row = response.json()
    turn, runtime, headers, read = await read_selected(client, session, row, selected)
    proposed = await client.post(
        runtime + "/tools",
        headers=headers,
        json={
            "turn_id": turn["turn_id"],
            "name": "prepare_proposal",
            "arguments": {
                "request_id": str(uuid4()),
                "rationale": "Clarify the instruction",
                "changes": [
                    {
                        "path": selected,
                        "base_digest": read["digest"],
                        "content": "Inspect the evidence carefully.\n",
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
    principal = Principal(user_id=ADMIN, role=Role.ADMIN)
    for task in tasks[1:] if edit_other_tasks else []:
        if lane == "repository":
            saved = await _put(
                client,
                benchmark,
                task["instruction_paths"][0],
                b"Prior instruction edit.\n",
                ADMIN,
            )
            assert saved.status_code == 200, saved.text
        else:
            draft = await create_or_resume_draft(
                session, bundle_storage, principal, UUID(task["task_id"])
            )
            await write_draft_file(
                session,
                bundle_storage,
                principal,
                draft.draft_id,
                "instruction.md",
                "Prior instruction edit.\n",
                expected_revision=draft.current_revision_id,
            )
    await session.commit()
    task_ids = [UUID(task["task_id"]) for task in tasks]
    base_digests = list(
        await session.scalars(
            sa.select(Task.archive_digest).where(Task.task_id.in_(task_ids))
        )
    )
    revisions = list(
        await session.execute(
            sa.select(TaskDraft.draft_id, DraftRevision.manifest_digest)
            .join(
                DraftRevision,
                DraftRevision.revision_id == TaskDraft.current_revision_id,
            )
            .where(TaskDraft.base_task_id.in_(task_ids))
        )
    )
    manifests = set(base_digests) | {digest for _, digest in revisions}
    configs = await _task_configs(bundle_storage, base_digests)
    original = bundle_storage.get_prefix
    manifest_sizes = {
        key: len(await original(key, 16 * 1024 * 1024 + 1)) for key in manifests
    }
    allowance = sum(manifest_sizes.values()) + sum(configs.values()) + 1
    if exceeds_budget and lane == "collection":
        allowance -= 2
    monkeypatch.setattr(limits, "MAX_MANIFEST_READ_BYTES", allowance)
    reads = []

    async def observe(key, max_bytes):
        """Record only manifests and configurations, including their probe bytes."""
        raw = await original(key, max_bytes)
        if key in manifests or key in configs:
            reads.append((key, len(raw)))
        return raw

    async def prepare(*args, **kwargs):
        """Move one real draft pointer after immutable discovery has completed."""
        inputs = await prepare_prompt_inputs(*args, **kwargs)
        if exceeds_budget and lane == "repository":
            preflight_reads = list(reads)
            db = args[0]
            draft = await create_or_resume_draft(
                db, bundle_storage, principal, task_ids[-1]
            )
            saved = await write_draft_file(
                db,
                bundle_storage,
                principal,
                draft.draft_id,
                "instruction.md",
                "Concurrent prompt revision.\n",
                expected_revision=draft.current_revision_id,
            )
            revision = await db.get_one(DraftRevision, saved.current_revision_id)
            manifests.add(revision.manifest_digest)
            await db.commit()
            # Exclude the concurrent writer, preserving measured comparison reads.
            reads[:] = preflight_reads
        return inputs

    monkeypatch.setattr(bundle_storage, "get_prefix", observe)
    monkeypatch.setattr(
        "ge_api.services.task_qa_prompt_reads.prepare_prompt_inputs", prepare
    )
    response = await client.post(route + "/experiment", headers=as_user(ADMIN))
    assert response.status_code == (409 if exceeds_budget else 200), response.text
    counts = Counter(key for key, _ in reads)
    assert all(count == 1 for count in counts.values()), counts
    assert sum(size for _, size in reads) <= allowance
    if exceeds_budget:
        assert "capacity" in response.json()["detail"]
        proposal = await session.get_one(
            TaskQaProposal, proposal_id, populate_existing=True
        )
        assert proposal.experiment == {}
    else:
        assert set(response.json()["task_drafts"]) == {
            str(task_id) for task_id in task_ids
        }
        assert len(response.json()["prompt_diffs"]) == (
            len(tasks) if edit_other_tasks else 1
        )
