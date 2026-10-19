"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import tomllib
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    DraftRevision,
    JobSubmission,
    TaskDraft,
    TaskShare,
    UserCredential,
)
from ge_api.deps import get_object_storage
from ge_api.routers import authoring as authoring_router
from ge_api.schemas import TaskRead, ValidityGateRead
from ge_api.services import task_workspace as task_workspace_service
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("layered", [True, False])
async def test_owner_reads_real_private_task_workspace_without_creating_a_draft(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    layered: bool,
) -> None:
    """Owner reads real private task workspace without creating a draft."""
    root = write_bundle(tmp_path / f"private-workspace-{layered}")
    rubric = root / "tests" / "quality" / "rubric.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text(
        """[judge]
judge = "claude-code"

[[criterion]]
id = "quality"
description = "Output is correct"
weight = 2.0
"""
    )
    expected_instruction = (root / "instruction.md").read_text()
    expected_task_toml = (root / "task.toml").read_text()
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        owner,
        root,
        layered=layered,
    )
    ingested.task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    expected_task = TaskRead.model_validate(ingested.task).model_dump(mode="json")
    expected_task["author_run_status"] = "not_run"
    # The fixture names a published image, so no source build needs admitting.
    expected_task["run_readiness"] = {
        "runnable": True,
        "admission": "image",
        "reason": None,
    }
    expected_gate = ValidityGateRead.model_validate(ingested.gate).model_dump(
        mode="json"
    )
    expected_gate["rungs"] = [
        {
            "rung": "nop",
            "status": "not_run",
            "job_id": None,
            "trial_id": None,
            "environment": None,
            "region": None,
        },
        {
            "rung": "oracle",
            "status": "not_run",
            "job_id": None,
            "trial_id": None,
            "environment": None,
            "region": None,
        },
        {
            "rung": "check",
            "status": "not_run",
            "job_id": None,
            "trial_id": None,
            "environment": None,
            "region": None,
        },
    ]

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    if not layered:
        # A `--no-layers` tarball cannot be read file by file; it is refused by
        # name with the command that re-stores it (SN-U4).
        assert response.status_code == 422, response.text
        assert "restore-layered" in response.json()["detail"]
        return
    assert response.status_code == 200, response.text
    assert response.json() == {
        "task": expected_task,
        "validity_gate": expected_gate,
        "instruction": expected_instruction,
        "task_toml": expected_task_toml,
        "config": tomllib.loads(expected_task_toml),
        # The corpus task is single-step with [verifier] environment_mode = "separate".
        "verifier_modes": {"task": "separate", "steps": []},
        "criteria": {
            "aggregation": "weighted_mean",
            "rubric_documents": [],
            "criteria": [
                {
                    "id": "quality",
                    "statement": "Output is correct",
                    "kind": "judge",
                    "path": "tests/quality/rubric.toml",
                    "dimension": "quality",
                    "function": "rk.llm_judge",
                    "config": {
                        "aggregation": "weighted_mean",
                        "mode": "batched",
                        "model": "claude-code",
                    },
                    "weight": 2.0,
                    "rubric": {
                        "type": "binary",
                        "judge": "claude-code",
                        "prompt": "Output is correct",
                        "files": [],
                        "negated": False,
                        "optional": False,
                    },
                    "shared": False,
                    "editable": True,
                }
            ],
        },
        "can_edit": True,
        "can_save_private": True,
        "can_run": True,
        # The corpus task names no agent timeout: short, so no continuation.
        "continue_until_budget": False,
    }
    assert response.headers["cache-control"] == "private, no-store"
    vary = {
        item.strip().lower()
        for item in response.headers["vary"].split(",")
        if item.strip()
    }
    assert "x-dev-user" in vary
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )

    operation = api_app.openapi()["paths"]["/tasks/{task_id}/workspace"]["get"]
    assert operation["operationId"] == "readTaskWorkspace"
    assert {"401", "404", "422", "503"}.issubset(operation["responses"])
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TaskWorkspaceRead"
    }


async def test_workspace_visibility_and_editability_are_server_authoritative(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "visibility-workspace")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(
        session,
        bundle_storage,
        owner,
        root,
        layered=True,
    )
    task = ingested.task
    path = f"/tasks/{task.task_id}/workspace"
    reviewer_headers = as_user(users["reviewer"])

    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    hidden = await client.get(path, headers=reviewer_headers)
    admin = await client.get(path, headers=as_user(users["admin"]))
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert admin.status_code == 200
    assert admin.json()["can_edit"] is True

    task.visibility = TaskVisibility.SHARED
    session.add(
        TaskShare(
            task_id=task.task_id,
            user_id=users["reviewer"],
            can_edit=True,
            granted_by=users["contributor"],
        )
    )
    await session.flush()
    shared = await client.get(path, headers=reviewer_headers)
    assert shared.status_code == 200
    assert shared.json()["can_edit"] is False

    task.visibility = TaskVisibility.COLLABORATIVE
    await session.flush()
    collaborative = await client.get(path, headers=reviewer_headers)
    assert collaborative.status_code == 200
    assert collaborative.json()["can_edit"] is True

    task.state = ReviewState.ACCEPTED
    task.visibility = TaskVisibility.LISTED
    await session.flush()
    listed = await client.get(path, headers=reviewer_headers)
    assert listed.status_code == 200
    assert listed.json()["can_edit"] is False

    for response in (hidden, admin, shared, collaborative, listed):
        assert response.headers["cache-control"] == "private, no-store"


async def test_collaborative_editor_can_create_and_edit_base_draft_until_revoked(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "collaborative-draft")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    owner_headers = as_user(users["contributor"])
    editor_headers = as_user(users["reviewer"])

    visibility = await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=owner_headers,
        json={"visibility": "collaborative"},
    )
    share = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=owner_headers,
        json={"user_id": users["reviewer"], "can_edit": True},
    )
    assert visibility.status_code == 200, visibility.text
    assert share.status_code == 201, share.text

    opened = await client.post(f"/tasks/{task.task_id}/drafts", headers=editor_headers)
    assert opened.status_code == 200, opened.text
    draft = opened.json()
    assert draft["contributor_id"] == users["contributor"]
    edited = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=editor_headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "content": "A collaborator authored this revision.\n",
        },
    )
    assert edited.status_code == 200, edited.text

    credential = UserCredential(
        user_id=users["reviewer"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="collaborative quality",
        secret_ref=f"test:collaborative-quality-{uuid4()}",
        fingerprint=uuid4().hex,
        hint="collaborative quality credential",
    )
    session.add(credential)
    await session.flush()
    gated = await client.post(
        f"/drafts/{draft['draft_id']}/gate",
        headers=editor_headers,
        json={
            "expected_revision_id": edited.json()["current"]["revision_id"],
            "credential_id": str(credential.credential_id),
            "estimated_usd": 0.0,
            "quality_estimated_usd": 0.0,
        },
    )
    assert gated.status_code == 202, gated.text
    job = await session.get(JobSubmission, UUID(gated.json()["job_id"]))
    assert job is not None and job.submitted_by == users["reviewer"]

    revoked = await client.delete(
        f"/tasks/{task.task_id}/shares/{users['reviewer']}",
        headers=owner_headers,
    )
    assert revoked.status_code == 204, revoked.text
    hidden_draft = await client.get(
        f"/drafts/{draft['draft_id']}", headers=editor_headers
    )
    hidden_workspace = await client.get(
        f"/tasks/{task.task_id}/workspace", headers=editor_headers
    )
    assert hidden_draft.status_code == 404
    assert hidden_workspace.status_code == 404


async def test_private_workspace_authorizes_before_touching_object_storage(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "private-before-storage")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()

    class _StorageMustNotBeCalled:
        def __getattr__(self, name: str):
            raise AssertionError(f"private workspace touched storage through {name}")

    api_app.dependency_overrides[get_object_storage] = _StorageMustNotBeCalled
    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["reviewer"]),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "authoring_not_found"
    assert response.headers["cache-control"] == "private, no-store"


async def test_superseded_workspace_remains_readable_but_is_not_editable(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    old_root = write_bundle(tmp_path / "superseded-old", name="history/old")
    new_root = write_bundle(tmp_path / "superseded-new", name="history/new")
    old_task = (
        await ingest_bundle(session, bundle_storage, owner, old_root, layered=True)
    ).task
    new_task = (
        await ingest_bundle(session, bundle_storage, owner, new_root, layered=True)
    ).task
    old_task.superseded_by_task_id = new_task.task_id
    await session.flush()

    response = await client.get(
        f"/tasks/{old_task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["task"]["superseded_by_task_id"] == str(new_task.task_id)
    assert response.json()["can_edit"] is False


async def test_benchmark_workspace_is_visible_but_not_editable_by_a_reader(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "benchmark-workspace")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            owner,
            root,
            layered=True,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
        )
    ).task
    assert task.visibility is TaskVisibility.BENCHMARK

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["reviewer"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["task"]["provenance"] == "benchmark_reference"
    assert response.json()["task"]["visibility"] == "benchmark"
    assert response.json()["can_edit"] is False


async def test_malformed_workspace_criteria_are_a_private_bounded_error(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "malformed-workspace")
    rubric = root / "tests" / "quality" / "rubric.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text("[[criterion]]\nid = [not valid TOML\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert response.json() == {
        "code": "authoring_validation",
        "detail": "criteria projection is invalid",
        "current_revision_id": None,
    }
    assert response.headers["cache-control"] == "private, no-store"


async def test_a_rubric_folder_run_by_rewardkit_lists_its_judge_criteria(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """`rewardkit tests/rubric` reads every judge toml in `tests/rubric/<dimension>/`;
    the code-review tasks keep theirs at `tests/rubric/recall/judge.toml`."""
    root = write_bundle(tmp_path / "rubric-folder")
    rubric = root / "tests" / "rubric" / "recall" / "judge.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text(
        "# One binary criterion per golden issue; the score is their weighted mean.\n"
        '[judge]\ntimeout = 600\nprompt_template = "prompt.md"\n\n'
        '[[criterion]]\nname = "pr-720-g01"\n'
        'description = "Empty mirror list passes installation"\n'
        'type = "binary"\nweight = 1.0\n\n'
        '[[criterion]]\nname = "pr-720-g04"\n'
        'description = "Refresh the verification after the review fix"\n'
        'type = "binary"\nweight = 2.0\n'
    )
    (rubric.parent / "prompt.md").write_text("Grade {criteria}\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    criteria = response.json()["criteria"]["criteria"]
    assert [(c["id"], c["dimension"], c["weight"]) for c in criteria] == [
        ("pr-720-g01", "recall", 1.0),
        ("pr-720-g04", "recall", 2.0),
    ]
    assert criteria[0]["path"] == "tests/rubric/recall/judge.toml"


@pytest.mark.parametrize(
    ("task_mode", "security_mode"),
    [("shared", "shared"), ("separate", "separate")],
)
async def test_workspace_config_carries_each_steps_verifier_mode(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    task_mode: str,
    security_mode: str,
) -> None:
    """Each step's own verifier mode, shaped like ge-d07-llm-judge, and Harbor's
    resolution of it: a step with no mode of its own inherits the task's."""
    root = write_bundle(tmp_path / f"step-verifier-modes-{task_mode}")
    toml = root / "task.toml"
    toml.write_text(
        toml.read_text().replace(
            'environment_mode = "separate"', f'environment_mode = "{task_mode}"', 1
        )
        + '\n[[steps]]\nname = "security"\n[steps.agent]\ntimeout_sec = 3600.0\n'
        '\n[[steps]]\nname = "validator"\n[steps.agent]\ntimeout_sec = 3600.0\n'
        '\n[steps.verifier]\ntimeout_sec = 900.0\nenvironment_mode = "separate"\n'
        "\n[steps.verifier.environment]\ncpus = 1\nmemory_mb = 2048\n"
    )
    for step in ("security", "validator"):
        (root / "steps" / step).mkdir(parents=True)
        (root / "steps" / step / "instruction.md").write_text(f"Step {step}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    config = response.json()["config"]
    assert config["verifier"]["environment_mode"] == task_mode
    assert [step["name"] for step in config["steps"]] == ["security", "validator"]
    assert "verifier" not in config["steps"][0]
    assert config["steps"][1]["verifier"]["environment_mode"] == "separate"
    assert config["steps"][1]["verifier"]["environment"] == {
        "cpus": 1,
        "memory_mb": 2048,
    }
    assert response.json()["verifier_modes"] == {
        "task": task_mode,
        "steps": [security_mode, "separate"],
    }


@pytest.mark.parametrize(
    ("task_toml", "parses"),
    [
        ('[task\nname = "acme/widget"\n', False),
        (
            '[task]\nname = "acme/widget"\n[verifier]\nenvironment_mode = "nowhere"\n',
            True,
        ),
    ],
)
async def test_workspace_survives_a_task_toml_harbor_no_longer_accepts(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_toml: str,
    parses: bool,
) -> None:
    """A stored task.toml that no longer parses or validates (a Harbor pin move) still
    serves the workspace; only the parsed views are absent."""
    root = write_bundle(tmp_path / f"stale-toml-{parses}")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    real_read = authoring_router.load_task_workspace

    async def stale_read(*args, **kwargs):  # type: ignore[no-untyped-def]
        """The real read with the stored task.toml swapped for one Harbor rejects."""
        workspace = await real_read(*args, **kwargs)
        return dataclasses.replace(workspace, task_toml=task_toml)

    monkeypatch.setattr(authoring_router, "load_task_workspace", stale_read)

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_toml"] == task_toml
    assert body["verifier_modes"] is None
    if parses:
        assert body["config"]["verifier"] == {"environment_mode": "nowhere"}
    else:
        assert body["config"] is None


async def test_workspace_serves_toml_dates_as_iso_strings(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TOML dates and times have no JSON form, so the read sends their ISO text."""
    root = write_bundle(tmp_path / "toml-dates")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    task_toml = (
        '[task]\nname = "acme/widget"\n[metadata]\nreleased = 2026-10-17\n'
        "reviewed = [2026-10-17T09:30:00, 09:30:00]\n"
    )
    real_read = authoring_router.load_task_workspace

    async def dated_read(*args, **kwargs):  # type: ignore[no-untyped-def]
        """The real read with a task.toml whose metadata holds TOML dates."""
        workspace = await real_read(*args, **kwargs)
        return dataclasses.replace(workspace, task_toml=task_toml)

    monkeypatch.setattr(authoring_router, "load_task_workspace", dated_read)

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["config"]["metadata"] == {
        "released": "2026-10-17",
        "reviewed": ["2026-10-17T09:30:00", "09:30:00"],
    }


async def test_a_steps_rubric_is_listed_under_its_step(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """A multi-step task keeps its rubric in a step's tests/, as the code-review team
    tasks do; its dimension carries the step, as the step's grades do."""
    root = write_bundle(tmp_path / "step-rubric")
    rubric = root / "steps" / "validator" / "tests" / "rubric" / "recall" / "judge.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text(
        '[judge]\ntimeout = 600\n\n[[criterion]]\nname = "pr-720-g01"\n'
        'description = "Empty mirror list passes installation"\n'
        'type = "binary"\nweight = 1.0\n'
    )
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    criteria = response.json()["criteria"]["criteria"]
    assert [(c["id"], c["dimension"]) for c in criteria] == [
        ("pr-720-g01", "validator/recall")
    ]


def test_a_symlinked_step_folder_is_refused_not_followed(tmp_path: Path) -> None:
    """A step folder that is a link would lead the criteria scan out of the task tree,
    so it is refused like a link under tests/."""
    from ge_api.services.authoring import AuthoringValidationError
    from ge_api.services.task_workspace import _criteria_sources

    outside = tmp_path / "outside" / "tests" / "recall"
    outside.mkdir(parents=True)
    (outside / "judge.toml").write_text('[judge]\n[[criterion]]\nname = "x"\n')
    root = tmp_path / "task"
    (root / "steps").mkdir(parents=True)
    (root / "steps" / "escape").symlink_to(
        tmp_path / "outside", target_is_directory=True
    )

    with pytest.raises(AuthoringValidationError, match="symbolic link"):
        _criteria_sources(root)


class _TaskSession:
    """Workspace source reads and derived writes without a database."""

    def __init__(self, task) -> None:
        """A session that returns *task*."""
        self.task = task

    async def scalar(self, statement):
        """The task, for any statement."""
        del statement
        return self.task

    async def get(self, model, key):
        """No row, for any lookup."""
        del model, key
        return None

    async def execute(self, statement):
        """Accept the derived display upsert while testing storage admission alone."""
        del statement


class _GatedStorage:
    """The real store, with every task-manifest read held until *release*."""

    def __init__(self, inner, manifests: set[str], *, threshold: int = 1) -> None:
        """Wrap *inner*, gating reads of *manifests* past *threshold*."""
        self._inner = inner
        self._manifests = manifests
        self._threshold = threshold
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.manifest_reads = 0
        self.active = 0
        self.peak = 0

    def __getattr__(self, name: str):
        """Everything else from the real store."""
        return getattr(self._inner, name)

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        """Hold manifest reads until released, counting overlap."""
        if digest not in self._manifests or max_bytes == 1:
            return await self._inner.get_prefix(digest, max_bytes)
        self.manifest_reads += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active >= self._threshold:
            self.started.set()
        try:
            await self.release.wait()
            return await self._inner.get_prefix(digest, max_bytes)
        finally:
            self.active -= 1


async def test_workspace_bounds_test_tree_entries_before_projection(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """Workspace bounds test tree entries before projection."""
    root = write_bundle(tmp_path / "bounded-workspace")
    for index in range(3):
        (root / "tests" / f"irrelevant-{index}.txt").write_text("x")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    monkeypatch.setattr(
        task_workspace_service,
        "MAX_TREE_ENTRIES",
        2,
        raising=False,
    )

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "task tests contain too many entries"


async def test_workspace_storage_failure_is_private_and_categorical(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """Workspace storage failure is private and categorical."""
    root = write_bundle(tmp_path / "unavailable-workspace")
    (root / "instruction.md").write_text("Unique unavailable workspace bytes.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    class _UnavailableStorage:
        """A store whose every read fails."""

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Fail as an offline store would."""
            del digest, max_bytes
            raise OSError("storage offline")

    api_app.dependency_overrides[get_object_storage] = _UnavailableStorage
    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 503
    assert response.json()["code"] == "layered_authoring_unavailable"
    assert response.headers["cache-control"] == "private, no-store"


async def test_workspace_same_revision_requests_share_one_read(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Concurrent requests for one task revision share a single in-flight read,
    and cancelling one requester does not cancel the read the other awaits."""
    root = write_bundle(tmp_path / "single-flight-workspace")
    (root / "instruction.md").write_text(f"Single flight {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    gated = _GatedStorage(bundle_storage, {task.archive_digest})
    requests = [
        asyncio.create_task(
            task_workspace_service.read_task_workspace(
                _TaskSession(task), gated, owner, task.task_id
            )
        )
        for _ in range(2)
    ]
    await asyncio.wait_for(gated.started.wait(), 2)
    await asyncio.sleep(0.05)
    requests[0].cancel()
    await asyncio.sleep(0.05)
    try:
        assert gated.manifest_reads == 1
    finally:
        gated.release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)

    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], task_workspace_service.TaskWorkspace)


async def test_workspace_distinct_revisions_obey_the_concurrency_bound(
    session, monkeypatch, users, bundle_storage, tmp_path: Path
) -> None:
    """Workspace distinct revisions obey the concurrency bound."""
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    tasks = []
    for index in range(3):
        root = write_bundle(
            tmp_path / f"bounded-workspace-{index}", name=f"acme/bounded-{index}"
        )
        tasks.append(
            (
                await ingest_bundle(session, bundle_storage, owner, root, layered=True)
            ).task
        )
    monkeypatch.setattr(
        task_workspace_service, "MAX_CONCURRENT_PROJECTIONS", 2, raising=False
    )
    gated = _GatedStorage(
        bundle_storage, {task.archive_digest for task in tasks}, threshold=2
    )
    requests = [
        asyncio.create_task(
            task_workspace_service.read_task_workspace(
                _TaskSession(task), gated, owner, task.task_id
            )
        )
        for task in tasks
    ]
    await asyncio.wait_for(gated.started.wait(), 2)
    await asyncio.sleep(0.05)
    try:
        assert gated.peak == 2
    finally:
        gated.release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)

    assert all(
        isinstance(result, task_workspace_service.TaskWorkspace) for result in results
    )


async def test_workspace_reuses_prepared_revision_between_requests(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """A second request uses the verified prepared revision without storage I/O."""
    root = write_bundle(tmp_path / "uncached-workspace")
    (root / "instruction.md").write_text(f"Uncached instruction {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    path = f"/tasks/{task.task_id}/workspace"
    reads: list[str] = []

    class _CountingStorage:
        """The real store, recording every read."""

        def __getattr__(self, name: str):
            """Everything else from the real store."""
            return getattr(bundle_storage, name)

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Record the read, then read through."""
            reads.append(digest)
            return await bundle_storage.get_prefix(digest, max_bytes)

    api_app.dependency_overrides[get_object_storage] = _CountingStorage
    first = await client.get(path, headers=as_user(users["contributor"]))
    assert first.status_code == 200, first.text
    after_first = reads.count(task.archive_digest)

    second = await client.get(path, headers=as_user(users["contributor"]))

    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    assert after_first > 0
    assert reads.count(task.archive_digest) == after_first


async def test_workspace_refuses_excess_criterion_files_before_reading_them(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "criterion-file-fanout")
    for dimension in ("alpha", "beta"):
        rubric = root / "tests" / dimension / "rubric.toml"
        rubric.parent.mkdir(parents=True)
        rubric.write_text(
            '[judge]\njudge = "claude-code"\n\n'
            f'[[criterion]]\nid = "{dimension}"\n'
            f'description = "{dimension}"\n'
        )
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    monkeypatch.setattr(task_workspace_service, "MAX_CRITERION_FILES", 1, raising=False)

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "task has too many criterion files"


async def test_workspace_hashing_and_projection_do_not_block_the_event_loop(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """Workspace hashing and projection do not block the event loop."""
    root = write_bundle(tmp_path / "threaded-workspace")
    (root / "instruction.md").write_text(f"Threaded workspace {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    request_thread = threading.get_ident()
    hash_threads: list[int] = []
    real_digest = task_workspace_service.harbor_content_digest

    def observed_digest(path, **kwargs) -> str:
        """Record the hashing thread, then hash."""
        hash_threads.append(threading.get_ident())
        return real_digest(path, **kwargs)

    monkeypatch.setattr(
        task_workspace_service,
        "harbor_content_digest",
        observed_digest,
    )

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert hash_threads and request_thread not in hash_threads


async def test_layered_workspace_reads_blobs_without_writing_a_tree(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browse path reads the displayed files only and writes nothing
    (principal, 2026-08-26 and 2026-10-01)."""
    import tempfile

    root = write_bundle(tmp_path / "fast-path-workspace")
    (root / "instruction.md").write_text("# unique instruction\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    await session.flush()

    def refuse(*args: object, **kwargs: object) -> object:
        """Fail the test on any filesystem write."""
        raise AssertionError("the workspace must not create a directory")

    monkeypatch.setattr(tempfile, "mkdtemp", refuse)
    monkeypatch.setattr(tempfile, "mkstemp", refuse)

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["instruction"].startswith("# unique instruction")


async def test_workspace_ignores_dot_and_dunder_dirs_as_dimensions(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """apex bundles ship tests/.lib/; treating it as a criteria dimension would
    suppress every top-level tests/*.py criterion."""
    root = write_bundle(tmp_path / "dot-dir-fast-path")
    (root / "instruction.md").write_text("# dot-dir uniqueness\n")
    rubric = root / "tests" / "quality" / "rubric.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text(
        """[judge]
judge = "claude-code"

[[criterion]]
id = "quality"
description = "Output is correct"
weight = 2.0
"""
    )
    lib = root / "tests" / ".lib"
    lib.mkdir(parents=True)
    # Poisoned on purpose: read as a criteria source, its unsupported
    # rewardkit import would fail the projection.
    (lib / "helper.py").write_text("import rewardkit.evil\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    await session.flush()

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    paths = [c["path"] for c in response.json()["criteria"]["criteria"]]
    assert paths == ["tests/quality/rubric.toml"], paths


def test_a_rootless_multi_step_bundle_projects_its_first_declared_step(
    tmp_path: Path,
) -> None:
    from ge_api.services.bundles import harbor_content_digest

    root = write_bundle(tmp_path / "multi-step")
    (root / "instruction.md").unlink()
    toml = root / "task.toml"
    toml.write_text(toml.read_text() + '\n[[steps]]\nname = "a"\n')
    (root / "steps" / "a").mkdir(parents=True)
    (root / "steps" / "a" / "instruction.md").write_text("Step a.\n")

    instruction, _, _ = task_workspace_service._project_workspace(
        root, harbor_content_digest(root)
    )

    assert instruction == "Step a.\n"


@pytest.mark.parametrize(
    "path,content,structured",
    [
        (
            "tests/grading_config.json",
            '{"verifiers":[{"verifier_id":"city","verifier_values":'
            '{"criteria":"States RMS is 1.00"}}]}',
            True,
        ),
        ("tests/rubric.md", "# Rubric\nStates RMS is 1.00", False),
        (
            "steps/research/tests/rubrics.json",
            '[{"rubric_text":"States RMS is 1.00"}]',
            False,
        ),
    ],
)
async def test_layered_workspace_fetches_native_rubric_blobs(
    client, session, users, bundle_storage, tmp_path, path, content, structured
):
    """The manifest selection must fetch every source the projection reads."""
    root = write_bundle(tmp_path / "native-workspace")
    source = root / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(content)
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    await session.flush()
    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 200, response.text
    projection = response.json()["criteria"]
    if structured:
        assert projection["criteria"][0]["statement"] == "States RMS is 1.00"
    else:
        assert projection["rubric_documents"] == [{"path": path, "content": content}]


async def test_cold_workspace_source_change_cannot_publish_old_content(
    session, users, bundle_storage, tmp_path, monkeypatch
):
    """A source replacement during object reads must never publish its old display."""
    from ge_api.db.tables import TaskDisplayProjection
    from ge_api.services.authoring import AuthoringStorageUnavailable

    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            owner,
            write_bundle(tmp_path / "cold-source-change"),
            layered=True,
        )
    ).task
    original = task_workspace_service._produce_projection

    async def changed(storage, archive_digest, expected_digest):
        """Replace the source after projecting the original immutable bundle."""
        projection = await original(storage, archive_digest, expected_digest)
        task.archive_digest = "sha256:" + "f" * 64
        await session.flush()
        return projection

    monkeypatch.setattr(task_workspace_service, "_produce_projection", changed)
    with pytest.raises(AuthoringStorageUnavailable, match="source changed"):
        await task_workspace_service.read_task_workspace(
            session, bundle_storage, owner, task.task_id
        )
    assert await session.get(TaskDisplayProjection, task.task_id) is None
