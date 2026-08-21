"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

import threading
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
from ge_api.schemas import TaskRead, ValidityGateRead
from ge_api.services import task_workspace as task_workspace_service
from ge_api.services.bundles import ingest_bundle
from ge_api.services.gate import bundle_path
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
    expected_gate = ValidityGateRead.model_validate(ingested.gate).model_dump(
        mode="json"
    )

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "task": expected_task,
        "validity_gate": expected_gate,
        "instruction": expected_instruction,
        "criteria": {
            "aggregation": "weighted_mean",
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
                }
            ],
        },
        "can_edit": True,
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


async def test_workspace_bounds_test_tree_entries_before_projection(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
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
    root = write_bundle(tmp_path / "unavailable-workspace")
    (root / "instruction.md").write_text("Unique unavailable workspace bytes.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    class _UnavailableStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise OSError("storage offline")

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise OSError("storage offline")

    api_app.dependency_overrides[get_object_storage] = _UnavailableStorage
    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 503
    assert response.json()["code"] == "layered_authoring_unavailable"
    assert response.headers["cache-control"] == "private, no-store"


async def test_workspace_reuses_verified_projection_after_cache_damage(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "corrupt-workspace")
    (root / "instruction.md").write_text(f"Original immutable instruction {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    path = f"/tasks/{task.task_id}/workspace"

    first = await client.get(path, headers=as_user(users["contributor"]))
    assert first.status_code == 200, first.text
    cached = bundle_path(
        api_app.state.services.settings.bundle_root,
        task.archive_digest,
    )
    (cached / "instruction.md").write_text("Corrupt cached instruction.\n")

    response = await client.get(path, headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    assert response.json() == first.json()


async def test_workspace_hashing_and_projection_do_not_block_the_event_loop(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "threaded-workspace")
    (root / "instruction.md").write_text(f"Threaded workspace {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    request_thread = threading.get_ident()
    hash_threads: list[int] = []
    real_digest = task_workspace_service.harbor_content_digest

    def observed_digest(path: Path) -> str:
        hash_threads.append(threading.get_ident())
        return real_digest(path)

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
