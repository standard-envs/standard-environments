"""Task QA reads the exact selected execution's immutable task bytes."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_plugin_inputs import _reads
from test_task_tree_api import _published_task, _write_bundle
from test_trial_artifacts_api import RUNNER, _run

from ge_api.db.tables import (
    CustomBenchmark,
    DraftRevision,
    DraftRevisionRun,
    RunGroup,
    RunGroupJob,
    RunGroupTask,
    RunGroupTaskRevision,
    TaskDraft,
)
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services import skill_refinement
from ge_api.services.skill_refinement import _task_grader_entries
from ge_api.services.task_qa import authorize_context, digest
from ge_api.services.task_qa_tools import QaTools
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.fixture(params=["direct", "group"])
async def arms(request, client, session, users, bundle_storage, tmp_path, api_app):
    """A published arm and edited arm share a task ID but retain different manifests."""
    task = await _published_task(
        session, bundle_storage, tmp_path, visibility=TaskVisibility.PRIVATE
    )
    baseline = await _run(session, tmp_path, task=task)
    edited = await _run(session, tmp_path, task=task)
    root = _write_bundle(tmp_path / "edited")
    (root / "instruction.md").write_text("Edited executed prompt.\n")
    step = root / "steps" / "review"
    step.mkdir(parents=True)
    (step / "instruction.md").write_text("Executed review step.\n")
    # The draft changed its grader too, and ships an answer the refiner never sees.
    (root / "tests" / "run.sh").write_text("#!/bin/sh\nexit 1\n")
    (step / "tests").mkdir()
    (step / "tests" / "check.py").write_text("assert True\n")
    (step / "solution").mkdir()
    (step / "solution" / "solve.sh").write_text("#!/bin/sh\n")
    (root / "solution").mkdir()
    (root / "solution" / "solve.sh").write_text("#!/bin/sh\n")
    stored = await bundle_storage.put_dir_layered(root)
    draft_id, revision_id = uuid4(), uuid4()
    draft = TaskDraft(
        draft_id=draft_id,
        base_task_id=task.task_id,
        contributor_id=RUNNER,
        org=task.org,
        name=task.name,
        current_revision_id=revision_id,
    )
    revision = DraftRevision(
        revision_id=revision_id,
        draft_id=draft_id,
        sequence=1,
        manifest_digest=stored.digest,
        harbor_digest=digest(b"edited task bytes"),
        created_by=RUNNER,
    )
    session.add(draft)
    await session.flush()
    session.add(revision)
    await session.flush()
    if request.param == "direct":
        session.add(
            DraftRevisionRun(
                job_id=edited.job_id,
                revision_id=revision_id,
                digest=revision.harbor_digest,
            )
        )
    else:
        benchmark = CustomBenchmark(
            owner_id=RUNNER,
            name="QA source selection",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="test",
        )
        session.add(benchmark)
        await session.flush()
        group = RunGroup(
            custom_benchmark_id=benchmark.benchmark_id,
            dataset_manifest_digest=digest(b"dataset"),
            submitted_by=RUNNER,
            idempotency_key=str(uuid4()),
            request_digest=digest(b"request"),
            task_set_digest=digest(b"task set"),
            n_attempts=1,
            selected_task_count=1,
            target_count=1,
            retry_max_retries=0,
            retry_spend_ceiling_usd=0,
            planned_trial_count=1,
            environment="docker",
        )
        session.add(group)
        await session.flush()
        session.add(
            RunGroupTask(
                group_id=group.group_id,
                task_id=task.task_id,
                ordinal=0,
                task_digest=task.digest,
                archive_digest=task.archive_digest,
            )
        )
        await session.flush()
        session.add_all(
            [
                RunGroupJob(
                    group_id=group.group_id, task_id=task.task_id, job_id=edited.job_id
                ),
                RunGroupTaskRevision(
                    group_id=group.group_id,
                    task_id=task.task_id,
                    draft_id=draft_id,
                    revision_id=revision_id,
                    revision_digest=revision.harbor_digest,
                    manifest_digest=stored.digest,
                ),
            ]
        )
    await session.flush()
    principal = Principal(user_id=RUNNER, role=Role.CONTRIBUTOR)
    context = await authorize_context(
        session,
        principal,
        None,
        {
            "task_ids": [str(task.task_id)],
            "job_ids": [str(baseline.job_id), str(edited.job_id)],
        },
    )
    turn = SimpleNamespace(
        turn_id=uuid4(), context=context, context_revision=1, evidence=[]
    )
    tools = QaTools(
        session,
        principal,
        SimpleNamespace(session_id=uuid4(), benchmark_id=None),
        turn,
        _reads(api_app, None),
    )
    return tools, task, baseline, edited, revision


async def test_each_arm_reads_its_executed_prompt_and_retains_identity(arms):
    """An edited arm cannot silently read its published task's different prompt."""
    tools, task, baseline, edited, revision = arms
    args = {"task_id": str(task.task_id), "path": "instruction.md"}
    before = await tools.task_file({**args, "job_id": str(baseline.job_id)})
    after = await tools.task_file({**args, "job_id": str(edited.job_id)})
    assert before["content"] == "Do the thing.\n"
    assert after["content"] == "Edited executed prompt.\n"
    source = after["source"]
    assert source["revision_id"] == str(revision.revision_id)
    assert source["manifest_digest"] == revision.manifest_digest
    assert source["task_digest"] == revision.harbor_digest
    assert source["job_id"] == str(edited.job_id)
    assert source["url"].startswith(
        f"/task-qa/{tools.conversation.session_id}/turns/{tools.turn.turn_id}/sources/"
    )
    listed = await tools.task_files({**args, "job_id": str(edited.job_id)})
    prompt = next(item for item in listed["items"] if item["path"] == "instruction.md")
    assert prompt["digest"] == source["digest"]


@pytest.mark.parametrize("operation", ["task_file", "task_files"])
async def test_different_selected_arms_require_job_selector(arms, operation):
    """Missing execution identity is an explicit ambiguity, not a guessed baseline."""
    tools, task, *_ = arms
    with pytest.raises(HTTPException) as raised:
        await getattr(tools, operation)(
            {"task_id": str(task.task_id), "path": "instruction.md"}
        )
    assert raised.value.status_code == 422
    assert "job_id" in raised.value.detail


async def test_context_discovers_frozen_execution_sources(arms):
    """The model can select the correct job and revision before reading a task file."""
    tools, task, baseline, edited, revision = arms
    context = await tools.context({})
    by_job = {source["job_id"]: source for source in context["task_sources"]}
    assert by_job[str(baseline.job_id)]["manifest_digest"] == task.archive_digest
    assert by_job[str(edited.job_id)]["revision_id"] == str(revision.revision_id)
    assert by_job[str(edited.job_id)]["manifest_digest"] == revision.manifest_digest


async def test_task_read_refuses_job_outside_selection(arms):
    """A model-supplied job ID cannot widen an otherwise selected task."""
    tools, task, *_ = arms
    with pytest.raises(HTTPException) as raised:
        await tools.task_file(
            {
                "task_id": str(task.task_id),
                "job_id": str(uuid4()),
                "path": "instruction.md",
            }
        )
    assert raised.value.status_code == 404


async def test_frozen_manifest_identity_is_revalidated(arms):
    """A changed source identity cannot replace the evidence saved with a turn."""
    tools, *_ = arms
    frozen = {
        **tools.turn.context,
        "task_sources": [
            {**source, "manifest_digest": digest(b"different manifest")}
            for source in tools.turn.context["task_sources"]
        ],
    }
    with pytest.raises(HTTPException) as raised:
        await authorize_context(tools.db, tools.principal, None, frozen)
    assert raised.value.status_code == 409


async def test_job_selector_cannot_read_a_different_task(arms):
    """An authorized execution is not authority to read an arbitrary task ID."""
    tools, _, _, edited, _ = arms
    with pytest.raises(HTTPException) as raised:
        await tools.task_file(
            {
                "task_id": str(uuid4()),
                "job_id": str(edited.job_id),
                "path": "instruction.md",
            }
        )
    assert raised.value.status_code == 404


async def test_source_access_is_rechecked_before_reading(arms):
    """A frozen manifest does not grant access to a private task for another user."""
    tools, task, _, edited, _ = arms
    tools.principal = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
    with pytest.raises(HTTPException) as raised:
        await tools.task_file(
            {
                "task_id": str(task.task_id),
                "job_id": str(edited.job_id),
                "path": "instruction.md",
            }
        )
    assert raised.value.status_code == 404


async def test_explicit_task_without_jobs_keeps_published_source(arms):
    """Older task-only conversations still read their authorized published bundle."""
    tools, task, *_ = arms
    tools.turn.context = {"task_ids": [str(task.task_id)]}
    value = await tools.task_file(
        {"task_id": str(task.task_id), "path": "instruction.md"}
    )
    assert value["content"] == "Do the thing.\n"
    assert value["source"]["job_id"] is None
    assert value["source"]["url"] == (
        f"/tasks/{task.task_id}?view=files&file=instruction.md"
    )


@pytest.fixture
async def overlay_arm(arms, bundle_storage, tmp_path):
    """A launch record points at real skill bytes injected separately from its task."""
    from ge_api.db.tables import JobSubmission, SkillOverlay
    from ge_api.services.skill_overlays import overlay_record
    from ge_api.services.task_qa import selected_context
    from ge_core.bundle import SKILL_OVERLAY_CONFIG_KEY

    tools, task, _, edited, _ = arms
    root = tmp_path / "overlay"
    folder = root / "review"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("Injected edited skill.\n")
    stored = await bundle_storage.put_dir_layered(root)
    overlay = SkillOverlay(
        owner_id=RUNNER,
        manifest_digest=stored.digest,
        folders=["review"],
        file_count=1,
        unpacked_bytes=23,
    )
    tools.db.add(overlay)
    await tools.db.flush()
    job = await tools.db.get(JobSubmission, edited.job_id)
    job.harbor_job_config = {
        **job.harbor_job_config,
        SKILL_OVERLAY_CONFIG_KEY: overlay_record(overlay),
    }
    await tools.db.flush()
    tools.turn.context = await authorize_context(
        tools.db, tools.principal, None, selected_context(tools.turn.context)
    )
    return tools, task, edited, overlay


async def test_injected_skill_reads_exact_overlay_manifest(overlay_arm):
    """Injected bytes have their own namespace and cannot masquerade as task files."""
    tools, task, edited, overlay = overlay_arm
    args = {
        "task_id": str(task.task_id),
        "job_id": str(edited.job_id),
        "source": "skill_overlay",
    }
    context = await tools.context({})
    source = next(
        row for row in context["task_sources"] if row["job_id"] == str(edited.job_id)
    )
    assert source["skill_overlay"]["manifest_digest"] == overlay.manifest_digest
    listing = await tools.task_files(args)
    assert "review/SKILL.md" in {row["path"] for row in listing["items"]}
    value = await tools.task_file({**args, "path": "review/SKILL.md"})
    assert value["content"] == "Injected edited skill.\n"
    assert value["source"]["namespace"] == "skill_overlay"
    assert value["source"]["overlay_id"] == str(overlay.overlay_id)
    assert value["source"]["manifest_digest"] == overlay.manifest_digest


async def test_injected_skill_never_falls_back_to_task_skill_path(overlay_arm):
    """A replaced skill path must be selected from the injected manifest explicitly."""
    tools, task, edited, _ = overlay_arm
    with pytest.raises(HTTPException) as raised:
        await tools.task_file(
            {
                "task_id": str(task.task_id),
                "job_id": str(edited.job_id),
                "path": "environment/skills/review/SKILL.md",
            }
        )
    assert raised.value.status_code == 422
    assert "skill_overlay" in raised.value.detail


async def test_removed_revision_binding_does_not_fall_back_to_published(arms):
    """Losing retained revision linkage cannot replace frozen edited evidence."""
    import sqlalchemy as sa

    tools, _, _, edited, revision = arms
    await tools.db.execute(
        sa.delete(DraftRevisionRun).where(DraftRevisionRun.job_id == edited.job_id)
    )
    await tools.db.execute(
        sa.delete(RunGroupTaskRevision).where(
            RunGroupTaskRevision.revision_id == revision.revision_id
        )
    )
    with pytest.raises(HTTPException) as raised:
        await authorize_context(tools.db, tools.principal, None, tools.turn.context)
    assert raised.value.status_code == 409


async def test_missing_task_file_is_a_tool_refusal(arms):
    """Missing retained paths return the same 404 contract as the task file API."""
    tools, task, _, edited, _ = arms
    with pytest.raises(HTTPException) as raised:
        await tools.call(
            "task_file",
            {
                "task_id": str(task.task_id),
                "job_id": str(edited.job_id),
                "path": "missing.md",
            },
        )
    assert raised.value.status_code == 404


async def test_overlay_folder_name_does_not_hide_unrelated_step(overlay_arm):
    """A review skill does not replace the task's steps/review instruction."""
    tools, task, edited, _ = overlay_arm
    value = await tools.call(
        "task_file",
        {
            "task_id": str(task.task_id),
            "job_id": str(edited.job_id),
            "path": "steps/review/instruction.md",
        },
    )
    assert value["content"] == "Executed review step.\n"
    assert value["source"]["namespace"] == "task"


async def test_citation_keeps_executed_revision_after_draft_advances(
    arms, client, session
):
    """Following a citation reads the frozen file, never the draft's current editor."""
    tools, task, _, edited, revision = arms
    result = await tools.task_file(
        {
            "task_id": str(task.task_id),
            "job_id": str(edited.job_id),
            "path": "instruction.md",
        }
    )
    conversation = TaskQaSession(
        session_id=tools.conversation.session_id,
        owner_id=RUNNER,
        context=tools.turn.context,
        plugin_version="test",
        model="test",
    )
    session.add(conversation)
    await session.flush()
    session.add(
        TaskQaTurn(
            turn_id=tools.turn.turn_id,
            session_id=conversation.session_id,
            request_id=uuid4(),
            message="Read prompt",
            context=tools.turn.context,
            context_revision=1,
            status="completed",
            evidence=tools.turn.evidence,
        )
    )
    later = DraftRevision(
        draft_id=revision.draft_id,
        parent_revision_id=revision.revision_id,
        sequence=2,
        manifest_digest=task.archive_digest,
        harbor_digest=task.digest,
        created_by=RUNNER,
    )
    session.add(later)
    await session.flush()
    draft = await session.get(TaskDraft, revision.draft_id)
    draft.current_revision_id = later.revision_id
    await session.commit()
    url = urlparse(result["source"]["url"]).path.replace(
        "/task-qa/", "/task-qa/sessions/", 1
    )
    response = await client.get(url, headers=as_user(RUNNER))
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "Edited executed prompt.\n"
    assert response.json()["source"]["revision_id"] == str(revision.revision_id)
    assert response.json()["source"]["digest"] == result["source"]["digest"]
    denied = await client.get(url, headers=as_user("dev-admin"))
    assert denied.status_code == 404
    missing = await client.get(
        url.rsplit("/", 1)[0] + "/missing", headers=as_user(RUNNER)
    )
    assert missing.status_code == 404


async def _grader_packet(tools, storage):  # noqa: ANN001, ANN202
    """The grader entries for *tools*' selection, and their decoded index."""
    entries = await _task_grader_entries(
        tools.db, storage, tools.principal, tools.turn.context
    )
    stored = next(entry for entry in entries if entry.path == "task-graders/index.json")
    return entries, json.loads(await storage.get_bytes(stored.digest))


async def test_each_execution_stages_the_grader_of_the_revision_it_ran(
    arms, bundle_storage
):
    """A draft run's tests reach the refiner from its own manifest, no solution."""
    tools, _, baseline, edited, revision = arms

    entries, index = await _grader_packet(tools, bundle_storage)

    folders = {row["job_id"]: row["grader_files"] for row in index}
    draft = folders[str(edited.job_id)]
    assert draft.endswith(revision.manifest_digest.removeprefix("sha256:"))
    assert folders[str(baseline.job_id)] != draft
    staged = {
        entry.path.removeprefix(f"{draft}/"): entry
        for entry in entries
        if entry.path.startswith(f"{draft}/")
    }
    assert set(staged) == {"task.toml", "tests/run.sh", "steps/review/tests/check.py"}
    grader = await bundle_storage.get_bytes(staged["tests/run.sh"].digest)
    assert grader == b"#!/bin/sh\nexit 1\n"


async def test_a_changed_source_identity_still_refuses_the_refinement(
    arms, bundle_storage
):
    """Revisions are append-only, so drift shows as a frozen identity that no longer
    matches what the job resolves to; that remains the existing 409."""
    tools, *_ = arms
    context = tools.turn.context
    frozen = [
        {**source, "task_digest": digest(b"selected earlier")}
        for source in context["task_sources"]
    ]

    with pytest.raises(HTTPException) as refused:
        await _task_grader_entries(
            tools.db,
            bundle_storage,
            tools.principal,
            {**context, "task_sources": frozen},
        )
    assert refused.value.status_code == 409


async def test_jobs_sharing_a_manifest_stage_it_once(arms, bundle_storage, monkeypatch):
    """Many attempts at one task add one folder, and each stays traceable to it."""
    tools, task, *_ = arms
    source = {"task_id": str(task.task_id), "revision_id": None, "task_digest": None}
    sources = [
        {**source, "job_id": str(uuid4()), "manifest_digest": task.archive_digest}
        for _ in range(2)
    ]
    monkeypatch.setattr(
        skill_refinement, "task_sources", AsyncMock(return_value=sources)
    )

    entries, index = await _grader_packet(tools, bundle_storage)

    assert [row["grader_files"] for row in index] == [index[0]["grader_files"]] * 2
    paths = [entry.path for entry in entries]
    assert len(paths) == len(set(paths))


async def test_distinct_manifests_are_read_together(arms, bundle_storage, monkeypatch):
    """A selection's manifests overlap, so preparation pays no serial read per task."""
    tools, task, *_ = arms
    source = {"task_id": str(task.task_id), "revision_id": None, "task_digest": None}
    sources = [
        {**source, "job_id": str(uuid4()), "manifest_digest": f"sha256:{digit * 64}"}
        for digit in "ab"
    ]
    monkeypatch.setattr(
        skill_refinement, "task_sources", AsyncMock(return_value=sources)
    )
    reading = set()
    both = asyncio.Event()

    async def grader_files(_storage, manifest):
        """Hold each read until every manifest is being read at once."""
        reading.add(manifest)
        if len(reading) == len(sources):
            both.set()
        await asyncio.wait_for(both.wait(), timeout=1)
        return []

    monkeypatch.setattr(skill_refinement, "_grader_files", grader_files)

    _, index = await _grader_packet(tools, bundle_storage)

    assert len(index) == len(sources)


async def test_a_manifest_missing_from_storage_is_recorded_and_does_not_refuse(
    arms, bundle_storage, monkeypatch
):
    """The run's evidence still informs the proposal; the gap is stated, not hidden."""
    tools, task, *_ = arms
    sources = [
        {
            "task_id": str(task.task_id),
            "job_id": str(uuid4()),
            "revision_id": None,
            "task_digest": None,
            "manifest_digest": digest(b"never stored"),
        },
        {
            "task_id": str(task.task_id),
            "job_id": None,
            "revision_id": None,
            "task_digest": None,
            "manifest_digest": None,
        },
    ]
    monkeypatch.setattr(
        skill_refinement, "task_sources", AsyncMock(return_value=sources)
    )

    entries, index = await _grader_packet(tools, bundle_storage)

    assert [entry.path for entry in entries] == ["task-graders/index.json"]
    assert [row["grader_files"] for row in index] == [None, None]
    assert all(row["unavailable"] for row in index)
