"""Benchmark skill refinement follows its canonical Prompts selection."""

from uuid import UUID, uuid4

import pytest
from analyses_api_support import _job
from prompt_workspace_helpers import as_new_commit
from test_plugin_runs_api import ADMIN
from test_prompt_workspaces_api import (
    ORCHESTRATOR,
    PROMPTS_MANIFEST,
    SKILLS,
    _linked,
    _put,
)
from test_repo_imports_api import _imports
from test_repo_imports_api import repo as repo  # noqa: F401
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import SkillOverlay
from ge_api.db.tables.skill_refinements import SkillRefinement
from ge_api.services import skill_refinement as service
from ge_api.services.task_tree import read_manifest, read_manifest_file
from ge_api.testing import as_user
from ge_core.layer_manifest import LayerEntry


@pytest.fixture
async def prompt_refinement(client, session, qa, repo):
    """A repository benchmark with two enabled skills and completed run evidence."""
    benchmark_id, source_id = await _linked(client, repo)
    imported = await _imports(client, source_id)
    task_id = imported[0]["tasks"][0]["task_id"]
    job = await _job(session, ADMIN)
    job.task_id = UUID(task_id)
    await session.commit()
    response = await client.post(
        "/task-qa/sessions",
        headers=as_user(ADMIN),
        json={
            "benchmark_id": benchmark_id,
            "context": {"task_ids": [task_id], "job_ids": [str(job.job_id)]},
        },
    )
    assert response.status_code == 201, response.text
    row = response.json()
    return (
        benchmark_id,
        f"/task-qa/sessions/{row['session_id']}",
        {
            "request_id": str(uuid4()),
            "objective": "Inspect checked evidence across enabled skills",
            "prompt_workspace": True,
            "editable_paths": [
                "review-orchestrator/SKILL.md",
                "review-security/SKILL.md",
            ],
            "expected_context_revision": row["context_revision"],
        },
    )


async def test_targets_follow_enabled_prompt_skills_not_global_plugins_or_uploads(
    client, session, bundle_storage, prompt_refinement
):
    """Canonical picks restrict the target, even with unrelated owned uploads."""
    benchmark_id, base, _ = prompt_refinement
    blob = await bundle_storage.put_bytes(b"Unrelated instructions")
    await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            LayerEntry("unrelated", directory=True),
            LayerEntry("unrelated/SKILL.md", blob.digest, 22),
        ],
        "Unrelated upload",
    )
    await session.commit()
    response = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "key": "benchmark:" + benchmark_id,
            "label": "Benchmark Prompts skills",
            "prompt_workspace": True,
            "paths": [
                "review-orchestrator/SKILL.md",
                "review-orchestrator/references/checklist.md",
                "review-security/SKILL.md",
            ],
            "default_paths": [
                "review-orchestrator/SKILL.md",
                "review-security/SKILL.md",
            ],
            "source_paths": {
                "review-orchestrator/SKILL.md": ORCHESTRATOR,
                "review-orchestrator/references/checklist.md": (
                    f"{SKILLS}/review-orchestrator/references/checklist.md"
                ),
                "review-security/SKILL.md": f"{SKILLS}/review-security/SKILL.md",
            },
        }
    ]
    changed = await client.put(
        f"/custom-benchmarks/{benchmark_id}/prompts/picks",
        headers=as_user("dev-contributor"),
        json={"skills": [f"{SKILLS}/review-security"], "files": []},
    )
    assert changed.status_code == 200, changed.text
    response = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert response.json()[0]["paths"] == ["review-security/SKILL.md"]
    assert "run-analysis" not in response.text
    assert "Unrelated" not in response.text


@pytest.mark.parametrize(
    "choice", ["missing", "empty", "skill", "support", "stale", "other_user"]
)
async def test_refinement_defaults_follow_the_callers_persisted_prompt_choices(
    client, prompt_refinement, choice
):
    """Saved per-user choices narrow defaults without removing bundled skill files."""
    benchmark_id, base, _ = prompt_refinement
    selected = {
        "empty": [],
        "skill": [ORCHESTRATOR],
        "support": [f"{SKILLS}/review-orchestrator/references/checklist.md"],
        "stale": ["disabled/SKILL.md", "src/templates/prompt.md"],
        "other_user": [ORCHESTRATOR],
    }
    if choice != "missing":
        saved = await client.put(
            f"/custom-benchmarks/{benchmark_id}/prompts/view",
            headers=as_user("dev-contributor" if choice == "other_user" else ADMIN),
            json={"open_paths": selected[choice], "selected_task_ids": []},
        )
        assert saved.status_code == 200, saved.text
    response = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    target = response.json()[0]
    assert target["paths"] == [
        "review-orchestrator/SKILL.md",
        "review-orchestrator/references/checklist.md",
        "review-security/SKILL.md",
    ]
    assert target["default_paths"] == (
        [path for path in target["paths"] if path.endswith("/SKILL.md")]
        if choice in {"missing", "other_user"}
        else [
            path
            for path, source in target["source_paths"].items()
            if source in selected[choice]
        ]
    )
    listing = await client.get(
        f"/custom-benchmarks/{benchmark_id}/prompts", headers=as_user(ADMIN)
    )
    assert listing.status_code == 200, listing.text
    current = await client.get(base, headers=as_user(ADMIN))
    assert current.status_code == 200, current.text
    assert target["default_paths"] == [
        path
        for path, source in target["source_paths"].items()
        if source in listing.json()["view"]["open_paths"]
    ]
    assert target["default_paths"] == [
        path
        for path, source in target["source_paths"].items()
        if source in current.json()["context"]["editable_paths"]
    ]


async def test_prepare_freezes_current_enabled_bundle_and_keeps_unselected_files(
    client, session, bundle_storage, prompt_refinement
):
    """Only chosen prose is editable, while the whole multi-skill tree is retained."""
    benchmark_id, base, body = prompt_refinement
    updated = await _put(
        client, benchmark_id, ORCHESTRATOR, b"Current edited orchestrator\n"
    )
    assert updated.status_code == 200, updated.text
    response = await client.post(
        base + "/refinements",
        headers=as_user(ADMIN),
        json={**body, "editable_paths": ["review-orchestrator/SKILL.md"]},
    )
    assert response.status_code == 200, response.text
    row = await session.get(SkillRefinement, UUID(response.json()["refinement_id"]))
    assert row.target["key"] == "benchmark:" + benchmark_id
    assert row.target["paths"] == ["review-orchestrator/SKILL.md"]
    assert row.target["prompt_workspace"] is True
    baseline = await session.get(SkillOverlay, row.base_overlay_id)
    entries = await read_manifest(bundle_storage, baseline.manifest_digest)
    assert {entry.path for entry in entries if not entry.directory} == {
        "review-orchestrator/SKILL.md",
        "review-orchestrator/references/checklist.md",
        "review-security/SKILL.md",
    }
    assert (
        await read_manifest_file(
            bundle_storage, entries, "review-orchestrator/SKILL.md"
        )
    ).content == "Current edited orchestrator\n"
    assert row.target["prompt_baseline_digest"] == baseline.manifest_digest
    assert row.analysis_id is None


@pytest.mark.parametrize("forged", ["plugin", "overlay", "disabled"])
async def test_prepare_rejects_targets_outside_the_current_prompts_selection(
    client, session, bundle_storage, prompt_refinement, forged
):
    """The server rejects forged targets and paths after a Prompts selection change."""
    benchmark_id, base, body = prompt_refinement
    if forged == "plugin":
        body = {
            **body,
            "prompt_workspace": False,
            "plugin": "run-analysis",
            "editable_paths": ["analyze-runs/SKILL.md"],
        }
    elif forged == "overlay":
        blob = await bundle_storage.put_bytes(b"Other skill")
        overlay = await service.overlay_from_entries(
            session,
            bundle_storage,
            ADMIN,
            [
                LayerEntry("other", directory=True),
                LayerEntry("other/SKILL.md", blob.digest, 11),
            ],
            "Other",
        )
        await session.commit()
        body = {
            **body,
            "prompt_workspace": False,
            "overlay_id": str(overlay.overlay_id),
            "editable_paths": ["other/SKILL.md"],
        }
    else:
        changed = await client.put(
            f"/custom-benchmarks/{benchmark_id}/prompts/picks",
            headers=as_user("dev-contributor"),
            json={"skills": [f"{SKILLS}/review-security"], "files": []},
        )
        assert changed.status_code == 200, changed.text
    response = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert response.status_code == 422, response.text
    assert "Prompt" in response.json()["detail"]


@pytest.mark.parametrize("changed_prompts", [False, True])
@pytest.mark.parametrize("with_parent", [False, True])
async def test_prepare_uses_current_prompt_drafts_despite_a_historical_activation(
    client, session, bundle_storage, prompt_refinement, changed_prompts, with_parent
):
    """Historical activations and proposal parents never replace saved drafts."""
    from dataclasses import replace

    from ge_api.db.tables.skill_refinements import SkillActivation

    benchmark_id, base, body = prompt_refinement
    current_content = b"Saved workspace instructions\n"
    saved = await _put(client, benchmark_id, ORCHESTRATOR, current_content)
    assert saved.status_code == 200, saved.text
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    baseline = await session.get(SkillOverlay, row.base_overlay_id)
    entries = await read_manifest(bundle_storage, baseline.manifest_digest)
    content = b"Privately adopted instructions\n"
    blob = await bundle_storage.put_bytes(content)
    candidate = await service.overlay_from_entries(
        session,
        bundle_storage,
        ADMIN,
        [
            replace(entry, digest=blob.digest, size=len(content))
            if entry.path == "review-orchestrator/SKILL.md"
            else entry
            for entry in entries
        ],
        "Active candidate",
    )
    row.candidate_overlay_id = candidate.overlay_id
    row.status = "active"
    row.feedback = [{"decision": "reject", "reason": "Review previous evidence"}]
    session.add(
        SkillActivation(
            owner_id=ADMIN,
            target_key=row.target["key"],
            refinement_id=row.refinement_id,
            history=[],
        )
    )
    await session.commit()
    if changed_prompts:
        current_content = b"New workspace instructions\n"
        edited = await _put(client, benchmark_id, ORCHESTRATOR, current_content)
        assert edited.status_code == 200, edited.text
    response = await client.post(
        base + "/refinements",
        headers=as_user(ADMIN),
        json={
            **body,
            "request_id": str(uuid4()),
            "parent_id": str(row.refinement_id) if with_parent else None,
        },
    )
    assert response.status_code == 200, response.text
    revision = await session.get(
        SkillRefinement, UUID(response.json()["refinement_id"])
    )
    current = await session.get(SkillOverlay, revision.base_overlay_id)
    current_entries = await read_manifest(bundle_storage, current.manifest_digest)
    current_file = await read_manifest_file(
        bundle_storage, current_entries, "review-orchestrator/SKILL.md"
    )
    assert current_file.content == current_content.decode()
    assert revision.base_overlay_id != candidate.overlay_id
    assert revision.target["prompt_baseline_digest"] == current.manifest_digest
    assert (current.manifest_digest != baseline.manifest_digest) == changed_prompts
    assert revision.target["expected_active_id"] == str(row.refinement_id)
    assert revision.parent_id == (row.refinement_id if with_parent else None)
    assert revision.feedback == (row.feedback if with_parent else [])
    await session.refresh(row)
    assert row.status == "active" and row.candidate_overlay_id == candidate.overlay_id


async def test_no_prompt_skills_gives_no_targets_and_cannot_prepare(
    client, prompt_refinement
):
    """Disabling every skill leaves no global fallback or hidden refinement target."""
    benchmark_id, base, body = prompt_refinement
    response = await client.put(
        f"/custom-benchmarks/{benchmark_id}/prompts/picks",
        headers=as_user("dev-contributor"),
        json={"skills": [], "files": []},
    )
    assert response.status_code == 200, response.text
    targets = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert targets.status_code == 200
    assert targets.json() == []
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 422, prepared.text


async def test_replay_uses_retained_scope_without_rebuilding_changed_prompts(
    client, prompt_refinement, monkeypatch
):
    """A retry reauthorizes frozen evidence without rebuilding the current workspace."""
    from ge_api.services import prompt_workspaces as workspace

    benchmark_id, base, body = prompt_refinement
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    changed = await client.put(
        f"/custom-benchmarks/{benchmark_id}/prompts/picks",
        headers=as_user("dev-contributor"),
        json={"skills": [], "files": []},
    )
    assert changed.status_code == 200, changed.text

    async def unexpected(*args, **kwargs):
        """A retained request must not rebuild its bundle."""
        pytest.fail("replay rebuilt the current Prompts workspace")

    monkeypatch.setattr(workspace, "build_overlays", unexpected)
    response = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert response.status_code == 200, response.text
    assert response.json()["refinement_id"] == prepared.json()["refinement_id"]


async def test_a_single_skill_plugin_evaluation_uses_its_repository_prompts(
    client, session, prompt_refinement, repo
):
    """Analysis skills are eligible through Prompts, without registry inference."""
    from test_prompt_workspaces_api import committed

    _, base, _ = prompt_refinement
    repo.install(
        committed(
            repo,
            files={f"{SKILLS}/analyze-runs/SKILL.md": b"Analyze checked evidence\n"},
            manifest=PROMPTS_MANIFEST,
        )
    )
    await as_new_commit(session)
    response = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert response.status_code == 200, response.text
    assert len(response.json()) == 1
    assert response.json()[0]["paths"] == ["analyze-runs/SKILL.md"]
    assert response.json()[0]["prompt_workspace"] is True
    assert "plugin" not in response.json()[0]


@pytest.mark.parametrize("invalid", ["utf8", "file_size", "packet_size"])
async def test_preparation_refuses_unsupported_editable_prompt_text(
    client, session, prompt_refinement, repo, invalid
):
    """Invalid selected text is refused before a refinement can queue execution."""
    from test_prompt_workspaces_api import committed

    _, base, body = prompt_refinement
    content = (
        b"\xff"
        if invalid == "utf8"
        else b"x" * (2 * 1024 * 1024 + (invalid == "file_size"))
    )
    paths = [
        f"review-orchestrator/file-{i}.md"
        for i in range(9 if invalid == "packet_size" else 1)
    ]
    files = {f"{SKILLS}/review-orchestrator/SKILL.md": b"Skill instructions\n"}
    files.update({f"{SKILLS}/{path}": content for path in paths})
    repo.install(committed(repo, files=files, manifest=PROMPTS_MANIFEST))
    await as_new_commit(session)
    response = await client.post(
        base + "/refinements",
        headers=as_user(ADMIN),
        json={**body, "editable_paths": paths},
    )
    assert response.status_code == 422, response.text
    assert {"utf8": "UTF-8", "file_size": "exceeds", "packet_size": "16 MiB"}[
        invalid
    ] in response.text


@pytest.mark.parametrize("invalid", ["revision", "evidence", "packet"])
async def test_rejected_preparation_does_not_retain_prompt_overlays(
    client, session, prompt_refinement, monkeypatch, invalid
):
    """Rejected preparation rolls back its generated overlays, even on late refusal."""
    import sqlalchemy as sa

    from ge_api.db.tables.task_qa import TaskQaSession

    benchmark_id, base, body = prompt_refinement
    edited = await _put(client, benchmark_id, ORCHESTRATOR, b"Edited instructions\n")
    assert edited.status_code == 200, edited.text
    if invalid == "revision":
        body = {
            **body,
            "expected_context_revision": body["expected_context_revision"] + 1,
        }
    elif invalid == "evidence":
        conversation = await session.get(TaskQaSession, UUID(base.rsplit("/", 1)[1]))
        conversation.context = {}
        await session.commit()
    else:
        monkeypatch.setattr(service, "MAX_PACKET_BYTES", 1)
    response = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert response.status_code == (409 if invalid == "revision" else 422), (
        response.text
    )
    # Match the production request dependency's rollback-on-error boundary.
    await session.rollback()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SkillOverlay)) == 0
    )


async def test_empty_overlay_is_a_stale_selection_refusal(
    client, prompt_refinement, monkeypatch
):
    """A changed selection that returns no bundle is a normal validation failure."""
    from ge_api.prompt_workspace_schemas import PromptOverlaysRead
    from ge_api.services import prompt_workspaces

    async def emptied(*args, **kwargs):
        """Represent a selection emptied while opening its repository snapshot."""
        return PromptOverlaysRead()

    monkeypatch.setattr(prompt_workspaces, "build_overlays", emptied)
    _, base, body = prompt_refinement
    response = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert response.status_code == 422, response.text
    assert "enabled Prompts skills" in response.text


async def test_preparation_uses_the_callers_shared_upload_slots(
    client, prompt_refinement
):
    """Two outstanding streams make a third preparation return the shared 429."""
    from collections.abc import AsyncGenerator
    from typing import cast

    from ge_api.deps import upload_slot
    from ge_core.ports.identity import Principal, Role

    _, base, body = prompt_refinement
    held = [upload_slot(Principal(user_id=ADMIN, role=Role.ADMIN)) for _ in range(2)]
    for slot in held:
        await anext(slot)
    try:
        response = await client.post(
            base + "/refinements", headers=as_user(ADMIN), json=body
        )
        assert response.status_code == 429, response.text
    finally:
        for slot in held:
            await cast(AsyncGenerator[None, None], slot).aclose()


@pytest.mark.parametrize("changed", ["unchanged", "edit", "support", "picks", "empty"])
async def test_activation_refuses_prompts_candidates_even_after_evaluation(
    client, session, bundle_storage, prompt_refinement, monkeypatch, changed
):
    """Prompts targets remain draft-only after evaluation or workspace changes."""
    from test_skill_refinement_api import evaluation_group

    from ge_api.db.tables.task_qa import TaskQaProposal
    from ge_api.services import run_groups

    benchmark_id, base, body = prompt_refinement
    edited = await _put(
        client, benchmark_id, ORCHESTRATOR, b"Prepared edited baseline\n"
    )
    assert edited.status_code == 200, edited.text
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    proposal = TaskQaProposal(
        session_id=row.session_id,
        request_id=uuid4(),
        rationale="Controlled comparison",
        changes=[],
        status="evaluation_ready",
        experiment={},
        result={"group_ids": [str(uuid4()), str(uuid4())]},
    )
    session.add(proposal)
    await session.flush()
    row.status, row.proposal_id, row.candidate_overlay_id = (
        "proposed",
        proposal.proposal_id,
        row.base_overlay_id,
    )
    await session.commit()

    async def scored(*args):
        """Use controlled completed evaluation projections without launching runs."""
        return evaluation_group(scored=1)

    monkeypatch.setattr(run_groups, "read_run_group", scored)
    if changed in {"edit", "support"}:
        path = (
            ORCHESTRATOR
            if changed == "edit"
            else f"{SKILLS}/review-orchestrator/references/checklist.md"
        )
        edited = await _put(client, benchmark_id, path, b"New Prompts baseline\n")
        assert edited.status_code == 200, edited.text
    elif changed in {"picks", "empty"}:
        picked = await client.put(
            f"/custom-benchmarks/{benchmark_id}/prompts/picks",
            headers=as_user("dev-contributor"),
            json={
                "skills": [f"{SKILLS}/review-security"] if changed == "picks" else [],
                "files": [],
            },
        )
        assert picked.status_code == 200, picked.text
    import sqlalchemy as sa

    before = await session.scalar(sa.select(sa.func.count()).select_from(SkillOverlay))
    response = await client.post(
        base + f"/refinements/{row.refinement_id}/decision",
        headers=as_user(ADMIN),
        json={"decision": "activate", "reason": "Reviewed completed comparison"},
    )
    assert response.status_code == 409, response.text
    assert "Prompts drafts" in response.text
    await session.rollback()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SkillOverlay))
        == before
    )


async def test_same_named_skills_are_refused_before_presenting_ambiguous_paths(
    client, session, prompt_refinement, repo
):
    """Canonical overlay names must be unique across all enabled repository roots."""
    from test_prompt_workspaces_api import committed

    _, base, _ = prompt_refinement
    manifest = PROMPTS_MANIFEST.replace(
        b'"src/plugin/skills"', b'"src/plugin/skills", "other/skills"'
    )
    repo.install(
        committed(
            repo,
            files={
                f"{SKILLS}/same/SKILL.md": b"First\n",
                "other/skills/same/SKILL.md": b"Second\n",
            },
            manifest=manifest,
        )
    )
    await as_new_commit(session)
    response = await client.get(base + "/refinement-targets", headers=as_user(ADMIN))
    assert response.status_code == 422, response.text
    assert "both named same" in response.text


async def test_transactional_prompt_build_retains_source_and_conversation_fences(
    isolated_engine, bundle_storage
):
    """Source and evidence locks survive the complete overlay stream."""
    from typing import cast

    import sqlalchemy as sa
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import CustomBenchmark, PromptWorkspace, User
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.services.prompt_workspaces import (
        ArchiveMember,
        WorkspaceBase,
        _build_overlay,
        _workspace,
    )
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="refinement-fence-owner", role=Role.ADMIN))
        await seed.flush()
        benchmark = CustomBenchmark(
            owner_id="refinement-fence-owner",
            name="fenced prompts",
            domain_keys=[],
            capability_keys=[],
            taxonomy_version="1",
        )
        seed.add(benchmark)
        await seed.flush()
        conversation = TaskQaSession(
            owner_id=benchmark.owner_id,
            benchmark_id=benchmark.benchmark_id,
            plugin_version="1",
            model="fixture",
            context={},
        )
        workspace = PromptWorkspace(
            benchmark_id=benchmark.benchmark_id, picked_skills=["old-skill"]
        )
        seed.add_all([conversation, workspace])
        await seed.commit()
        benchmark_id, session_id = benchmark.benchmark_id, conversation.session_id

    async def contents():
        """A bounded repository skill stream, including its canonical entrypoint."""
        yield b"Instructions\n"

    async with factory() as preparing, factory() as changing:
        await service.live_refinement_benchmark(preparing, benchmark_id, lock=True)
        await preparing.get(TaskQaSession, session_id, with_for_update=True)
        cached = await preparing.get(PromptWorkspace, workspace.workspace_id)
        changed = await changing.get(PromptWorkspace, workspace.workspace_id)
        assert changed is not None
        changed.picked_skills = []
        await changing.commit()
        from types import SimpleNamespace

        locked_workspace = await _workspace(
            preparing,
            cast(WorkspaceBase, SimpleNamespace(benchmark=benchmark, can_edit=True)),
            create=False,
        )
        assert locked_workspace is not None
        assert locked_workspace is cached
        assert locked_workspace.picked_skills == []
        await _build_overlay(
            preparing,
            bundle_storage,
            "refinement-fence-owner",
            "fenced skill",
            [ArchiveMember("example/SKILL.md", 13, 0o644, contents)],
            "ge-sk-",
            preserve_transaction=True,
        )
        for table, key, value in (
            (CustomBenchmark, "benchmark_id", benchmark_id),
            (TaskQaSession, "session_id", session_id),
            (PromptWorkspace, "workspace_id", workspace.workspace_id),
        ):
            with pytest.raises(DBAPIError) as locked:
                await changing.scalar(
                    sa.select(table)
                    .where(getattr(table, key) == value)
                    .with_for_update(nowait=True)
                )
            assert getattr(locked.value.orig, "sqlstate", None) == "55P03"
            await changing.rollback()
        await preparing.rollback()
        assert (
            await changing.scalar(sa.select(sa.func.count()).select_from(SkillOverlay))
            == 0
        )


@pytest.mark.parametrize("benchmark", [True, False])
async def test_preparation_without_snapshot_inputs_creates_no_refinement(
    client, session, api_app, prompt_refinement, benchmark
):
    """Missing GitHub or benchmark refuses preparation before retaining a row."""
    import sqlalchemy as sa

    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_api.deps import get_optional_github_app

    _, base, body = prompt_refinement
    if benchmark:
        api_app.dependency_overrides[get_optional_github_app] = lambda: None
    else:
        conversation = await session.get(TaskQaSession, UUID(base.rsplit("/", 1)[1]))
        conversation.benchmark_id = None
        await session.commit()
    try:
        response = await client.post(
            base + "/refinements", headers=as_user(ADMIN), json=body
        )
    finally:
        api_app.dependency_overrides.pop(get_optional_github_app, None)
    assert response.status_code == (503 if benchmark else 422), response.text
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(SkillRefinement))
        == 0
    )


async def test_historical_prompts_activation_can_still_roll_back(
    client, session, prompt_refinement
):
    """Draft-only decisions preserve the reset path for historical active baselines."""
    from ge_api.db.tables.skill_refinements import SkillActivation

    _, base, body = prompt_refinement
    prepared = await client.post(
        base + "/refinements", headers=as_user(ADMIN), json=body
    )
    assert prepared.status_code == 200, prepared.text
    row = await session.get(SkillRefinement, UUID(prepared.json()["refinement_id"]))
    row.status, row.candidate_overlay_id = "active", row.base_overlay_id
    activation = SkillActivation(
        owner_id=ADMIN,
        target_key=row.target["key"],
        refinement_id=row.refinement_id,
        history=[{"decision": "activate", "refinement_id": str(row.refinement_id)}],
    )
    session.add(activation)
    await session.commit()
    response = await client.post(
        base + f"/refinements/{row.refinement_id}/decision",
        headers=as_user(ADMIN),
        json={
            "decision": "rollback",
            "reason": "Reset historical private baseline",
            "expected_active_id": str(row.refinement_id),
        },
    )
    assert response.status_code == 200, response.text
    await session.refresh(row)
    await session.refresh(activation)
    assert row.status == "rolled_back" and activation.refinement_id is None
