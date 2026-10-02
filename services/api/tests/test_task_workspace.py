"""Public contract for reading an immutable task as an authoring workspace."""

from __future__ import annotations

import asyncio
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

    assert response.status_code == 200, response.text
    assert response.json() == {
        "task": expected_task,
        "validity_gate": expected_gate,
        "instruction": expected_instruction,
        "task_toml": expected_task_toml,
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


async def _no_fast_path(*args: object, **kwargs: object) -> None:
    """Pin a test to the materialise path: these tests assert slow-path
    properties (snapshot hygiene, whole-tree digest attestation, thread
    offloading) that the layered fast path legitimately skips."""
    return None


async def test_workspace_bounds_test_tree_entries_before_projection(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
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


async def test_workspace_private_projection_is_cleaned_on_success(
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
    root = write_bundle(tmp_path / "temporary-workspace-success")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    projection_root = tmp_path / "success-projections"

    workspace = await task_workspace_service.read_task_workspace(
        session,
        bundle_storage,
        projection_root,
        owner,
        task.task_id,
    )

    assert workspace.task_toml == (root / "task.toml").read_text()
    assert projection_root.is_dir()
    assert list(projection_root.iterdir()) == []


async def test_workspace_private_projection_is_cleaned_on_storage_and_digest_failure(
    session,
    monkeypatch,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
    root = write_bundle(tmp_path / "temporary-workspace-failure")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task

    class _UnavailableStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            del digest
            (target / "partial-private-bytes").write_bytes(b"partial")
            raise OSError("storage offline")

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise OSError("storage offline")

    storage_root = tmp_path / "storage-failure-projections"
    with pytest.raises(task_workspace_service.AuthoringStorageUnavailable):
        await task_workspace_service.read_task_workspace(
            session,
            _UnavailableStorage(),
            storage_root,
            owner,
            task.task_id,
        )
    assert storage_root.is_dir()
    assert list(storage_root.iterdir()) == []

    digest_root = tmp_path / "digest-failure-projections"
    monkeypatch.setattr(
        task_workspace_service,
        "harbor_content_digest",
        lambda path, **kwargs: "sha256:" + "0" * 64,
    )
    with pytest.raises(task_workspace_service.AuthoringValidationError):
        await task_workspace_service.read_task_workspace(
            session,
            bundle_storage,
            digest_root,
            owner,
            task.task_id,
        )
    assert digest_root.is_dir()
    assert list(digest_root.iterdir()) == []


async def test_workspace_private_projection_is_cleaned_on_cancellation(
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "temporary-workspace-cancel")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    started = asyncio.Event()
    release = asyncio.Event()

    class _BlockingStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            del digest
            (target / "live-private-bytes").write_bytes(b"live")
            started.set()
            await release.wait()

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise AssertionError("layered materialisation unexpectedly fell back")

    projection_root = tmp_path / "cancelled-projections"
    request = asyncio.create_task(
        task_workspace_service.read_task_workspace(
            session,
            _BlockingStorage(),
            projection_root,
            owner,
            task.task_id,
        )
    )
    await started.wait()
    request.cancel()
    await asyncio.sleep(0)
    assert not request.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert projection_root.is_dir()
    assert list(projection_root.iterdir()) == []


async def test_workspace_same_key_misses_share_one_threaded_materialisation(
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "single-flight-workspace")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    started = threading.Event()
    release = threading.Event()
    calls = 0
    counter_lock = threading.Lock()

    class _TaskSession:
        async def scalar(self, statement):
            del statement
            return task

        async def get(self, model, key):
            del model, key
            return None

    class _SlowStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            await asyncio.to_thread(self._materialise, digest, target)

        def _materialise(self, digest: str, target: Path) -> None:
            nonlocal calls
            with counter_lock:
                calls += 1
            started.set()
            assert release.wait(timeout=5)
            bundle_storage._materialise_sync(digest, target)

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise AssertionError("layered materialisation unexpectedly fell back")

    projection_root = tmp_path / "single-flight-projections"
    requests = [
        asyncio.create_task(
            task_workspace_service.read_task_workspace(
                _TaskSession(), _SlowStorage(), projection_root, owner, task.task_id
            )
        )
        for _ in range(2)
    ]
    assert await asyncio.to_thread(started.wait, 2)
    requests[0].cancel()
    await asyncio.sleep(0.05)
    try:
        assert calls == 1
        assert not requests[0].done()
    finally:
        release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)

    assert isinstance(results[0], asyncio.CancelledError)
    assert isinstance(results[1], task_workspace_service.TaskWorkspace)
    assert projection_root.is_dir()
    assert list(projection_root.iterdir()) == []


async def test_workspace_distinct_key_misses_obey_global_threaded_bound(
    session,
    monkeypatch,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    tasks = []
    for index in range(3):
        root = write_bundle(
            tmp_path / f"bounded-materialisation-{index}",
            name=f"acme/bounded-{index}",
        )
        tasks.append(
            (
                await ingest_bundle(session, bundle_storage, owner, root, layered=True)
            ).task
        )
    monkeypatch.setattr(
        task_workspace_service,
        "MAX_CONCURRENT_PROJECTIONS",
        2,
        raising=False,
    )
    started = threading.Event()
    release = threading.Event()
    counter_lock = threading.Lock()
    active = 0
    peak = 0

    class _TaskSession:
        def __init__(self, task) -> None:
            self.task = task

        async def scalar(self, statement):
            del statement
            return self.task

        async def get(self, model, key):
            del model, key
            return None

    class _SlowStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            await asyncio.to_thread(self._materialise, digest, target)

        def _materialise(self, digest: str, target: Path) -> None:
            nonlocal active, peak
            with counter_lock:
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    started.set()
            try:
                assert release.wait(timeout=5)
                bundle_storage._materialise_sync(digest, target)
            finally:
                with counter_lock:
                    active -= 1

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise AssertionError("layered materialisation unexpectedly fell back")

    projection_root = tmp_path / "bounded-projections"
    requests = [
        asyncio.create_task(
            task_workspace_service.read_task_workspace(
                _TaskSession(task),
                _SlowStorage(),
                projection_root,
                owner,
                task.task_id,
            )
        )
        for task in tasks
    ]
    assert await asyncio.to_thread(started.wait, 2)
    await asyncio.sleep(0.05)
    try:
        assert peak == 2
    finally:
        release.set()
        results = await asyncio.gather(*requests, return_exceptions=True)

    assert all(
        isinstance(result, task_workspace_service.TaskWorkspace) for result in results
    )
    assert list(projection_root.iterdir()) == []


async def test_cancelled_workspace_waits_for_thread_then_cleans_and_caches_exact_value(
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    root = write_bundle(tmp_path / "cancelled-thread-workspace")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class _TaskSession:
        async def scalar(self, statement):
            del statement
            return task

        async def get(self, model, key):
            del model, key
            return None

    class _SlowStorage:
        async def materialise_dir(self, digest: str, target: Path) -> None:
            await asyncio.to_thread(self._materialise, digest, target)

        def _materialise(self, digest: str, target: Path) -> None:
            started.set()
            try:
                assert release.wait(timeout=5)
                bundle_storage._materialise_sync(digest, target)
            finally:
                finished.set()

        async def extract_dir(self, digest: str, target: Path) -> None:
            del digest, target
            raise AssertionError("layered materialisation unexpectedly fell back")

    projection_root = tmp_path / "cancelled-thread-projections"
    request = asyncio.create_task(
        task_workspace_service.read_task_workspace(
            _TaskSession(), _SlowStorage(), projection_root, owner, task.task_id
        )
    )
    assert await asyncio.to_thread(started.wait, 2)
    request.cancel()
    await asyncio.sleep(0.05)
    waited_for_worker = not request.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert await asyncio.to_thread(finished.wait, 2)

    assert waited_for_worker
    assert list(projection_root.iterdir()) == []

    class _StorageMustNotBeCalled:
        def __getattr__(self, name: str):
            raise AssertionError(f"verified cache touched storage through {name}")

    cached = await task_workspace_service.read_task_workspace(
        _TaskSession(), _StorageMustNotBeCalled(), projection_root, owner, task.task_id
    )
    assert cached.task_toml == (root / "task.toml").read_text()


async def test_workspace_reuses_verified_value_without_rematerialising(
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

    class _StorageMustNotBeCalled:
        def __getattr__(self, name: str):
            raise AssertionError(f"cached workspace touched storage through {name}")

    api_app.dependency_overrides[get_object_storage] = _StorageMustNotBeCalled

    response = await client.get(path, headers=as_user(users["contributor"]))

    assert response.status_code == 200, response.text
    assert response.json() == first.json()


async def test_workspace_returns_only_bytes_captured_before_digest_attestation(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
    root = write_bundle(tmp_path / "task-toml-mutation-window")
    expected_task_toml = (root / "task.toml").read_text()
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    real_digest = task_workspace_service.harbor_content_digest

    def mutate_after_hash(path: Path, **kwargs) -> str:
        digest = real_digest(path, **kwargs)
        (path / "task.toml").write_text('name = "attacker/replaced"\n')
        return digest

    monkeypatch.setattr(
        task_workspace_service,
        "harbor_content_digest",
        mutate_after_hash,
    )

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["task_toml"] == expected_task_toml
    assert "attacker/replaced" not in response.text


async def test_workspace_digest_attests_captured_bytes_when_disk_is_restored(
    client,
    monkeypatch,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
    root = write_bundle(tmp_path / "restored-task-toml")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    real_read = task_workspace_service._read_text
    real_digest = task_workspace_service.harbor_content_digest
    captured: dict[str, object] = {}

    def swap_for_read(path: Path, *, label: str) -> str:
        if label != "task.toml":
            return real_read(path, label=label)
        original = path.read_bytes()
        attacker = original.replace(b"acme/widget", b"acme/gadget", 1)
        assert attacker != original and len(attacker) == len(original)
        path.write_bytes(attacker)
        captured["path"] = path
        captured["original"] = original
        return real_read(path, label=label)

    def restore_before_hash(path: Path, **kwargs) -> str:
        task_toml = captured["path"]
        assert isinstance(task_toml, Path)
        original = captured["original"]
        assert isinstance(original, bytes)
        task_toml.write_bytes(original)
        return real_digest(path, **kwargs)

    monkeypatch.setattr(task_workspace_service, "_read_text", swap_for_read)
    monkeypatch.setattr(
        task_workspace_service,
        "harbor_content_digest",
        restore_before_hash,
    )

    response = await client.get(
        f"/tasks/{task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 422
    assert response.json()["detail"] == (
        "stored task bundle does not match its Harbor digest"
    )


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
    monkeypatch.setattr(task_workspace_service, "_project_from_manifest", _no_fast_path)
    root = write_bundle(tmp_path / "threaded-workspace")
    (root / "instruction.md").write_text(f"Threaded workspace {uuid4()}.\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    task = (
        await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    ).task
    request_thread = threading.get_ident()
    hash_threads: list[int] = []
    real_digest = task_workspace_service.harbor_content_digest

    def observed_digest(path: Path, **kwargs) -> str:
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


async def test_layered_workspace_reads_blobs_without_materialising(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browse path must not pull the whole bundle (principal, 2026-08-26:
    gigabytes of transfer to display kilobytes of text). A layered bundle's
    projection comes from per-blob reads, each verified by its manifest
    digest, so materialise_bundle must never run for it."""
    root = write_bundle(tmp_path / "fast-path-workspace")
    (root / "instruction.md").write_text(
        "# unique instruction so the projection cache cannot serve a prior "
        "test's bundle\n"
    )
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    await session.flush()

    def refuse(*args: object, **kwargs: object) -> object:
        raise AssertionError("materialise_bundle must not run for a layered read")

    monkeypatch.setattr(task_workspace_service, "materialise_bundle", refuse)

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.json()["instruction"].startswith("# unique instruction")


async def test_fast_path_ignores_dot_and_dunder_dirs_as_dimensions(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apex bundles ship tests/.lib/; treating it as a criteria dimension
    suppressed every top-level tests/*.py criterion on the fast path while
    the materialise path kept them — the browsed projection must match."""
    root = write_bundle(tmp_path / "dot-dir-fast-path")
    (root / "instruction.md").write_text("# dot-dir fast path uniqueness\n")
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
    # Poisoned on purpose: if .lib were treated as a dimension, this file
    # would be read as a criteria source and its unsupported rewardkit import
    # would fail the projection — the fixed path never opens it.
    (lib / "helper.py").write_text("import rewardkit.evil\n")
    owner = Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR)
    ingested = await ingest_bundle(session, bundle_storage, owner, root, layered=True)
    await session.flush()

    def refuse(*args: object, **kwargs: object) -> object:
        raise AssertionError("materialise_bundle must not run for a layered read")

    monkeypatch.setattr(task_workspace_service, "materialise_bundle", refuse)

    response = await client.get(
        f"/tasks/{ingested.task.task_id}/workspace",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    # The bundle's real top-level criteria survive; nothing under .lib leaks.
    paths = [c["path"] for c in payload["criteria"]["criteria"]]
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
