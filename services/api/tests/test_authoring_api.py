"""HTTP contract for private, bundle-native authoring drafts.

These tests use the real ASGI application, PostgreSQL schema, transactional
authoring service, and layered filesystem CAS.  This slice intentionally stops
before finalization: API writes may append draft revisions but never mint or
mutate an immutable ``Task``.
"""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa

from ge_api.db.tables import DraftRevision, Task, TaskDraft
from ge_api.deps import get_object_storage
from ge_api.main import create_app
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


def test_every_authoring_operation_documents_its_authentication_error() -> None:
    document = create_app().openapi()
    operations = (
        document["paths"]["/tasks/{task_id}/drafts"]["post"],
        document["paths"]["/drafts/{draft_id}"]["get"],
        document["paths"]["/drafts/{draft_id}/tree"]["get"],
        document["paths"]["/drafts/{draft_id}/files/{path}"]["get"],
        document["paths"]["/drafts/{draft_id}/files/{path}"]["put"],
    )
    schema_ref = "#/components/schemas/AuthenticationErrorRead"

    for operation in operations:
        response = operation["responses"]["401"]
        assert response["content"]["application/json"]["schema"] == {"$ref": schema_ref}
        assert response["headers"]["WWW-Authenticate"]["schema"] == {"type": "string"}

    schema = document["components"]["schemas"]["AuthenticationErrorRead"]
    assert schema["required"] == ["detail"]
    assert schema["properties"]["detail"]["type"] == "string"


async def _seed_task(session, storage, root: Path, *, layered: bool = True) -> Task:
    return (
        await ingest_bundle(
            session,
            storage,
            OWNER,
            write_bundle(root),
            layered=layered,
        )
    ).task


async def _open_draft(client, users, task: Task) -> dict:
    response = await client.post(
        f"/tasks/{task.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 200, response.text
    _assert_private(response)
    return response.json()


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    vary = {
        item.strip().lower()
        for item in response.headers["vary"].split(",")
        if item.strip()
    }
    assert "x-dev-user" in vary


async def test_create_or_resume_current_owned_task_is_idempotent(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")

    first_response = await client.post(
        f"/tasks/{task.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )
    resumed_response = await client.post(
        f"/tasks/{task.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )

    assert first_response.status_code == 200, first_response.text
    assert resumed_response.status_code == 200, resumed_response.text
    _assert_private(first_response)
    _assert_private(resumed_response)
    first = first_response.json()
    resumed = resumed_response.json()
    assert resumed == first
    assert first == {
        "draft_id": first["draft_id"],
        "base_task_id": str(task.task_id),
        "org": task.org,
        "name": task.name,
        "contributor_id": users["contributor"],
        "updated_at": first["updated_at"],
        "state": "draft",
        "submission_id": None,
        "author_run_status": "not_run",
        "current": {
            "revision_id": first["current"]["revision_id"],
            "sequence": 1,
            "manifest_digest": task.archive_digest,
            "harbor_digest": task.digest,
        },
    }
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 1
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1


async def test_draft_detail_reopens_the_exact_private_authoring_state(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    path = f"/drafts/{draft['draft_id']}"

    owner = await client.get(path, headers=as_user(users["contributor"]))
    admin = await client.get(path, headers=as_user(users["admin"]))
    hidden = await client.get(path, headers=as_user(users["reviewer"]))

    assert owner.status_code == 200, owner.text
    assert admin.status_code == 200, admin.text
    detail = owner.json()
    assert admin.json() == detail
    assert detail == {
        **draft,
        "contributor_id": users["contributor"],
        "updated_at": detail["updated_at"],
        "state": "draft",
        "submission_id": None,
        "author_run_status": "not_run",
    }
    assert detail["updated_at"].endswith("Z")
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    for response in (owner, admin, hidden):
        _assert_private(response)


async def test_only_the_current_task_version_can_open_a_draft(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    first = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    (root / "instruction.md").write_text("current version\n")
    second = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task

    stale = await client.post(
        f"/tasks/{first.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )
    current = await client.post(
        f"/tasks/{second.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )

    assert stale.status_code == 409
    assert stale.json()["code"] == "authoring_conflict"
    assert stale.json()["current_revision_id"] is None
    _assert_private(stale)
    assert current.status_code == 200, current.text


async def test_draft_tree_is_owner_or_admin_only_with_hidden_not_found(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    path = f"/drafts/{draft['draft_id']}/tree?limit=1"

    hidden = await client.get(path, headers=as_user(users["reviewer"]))
    owner = await client.get(path, headers=as_user(users["contributor"]))
    admin = await client.get(path, headers=as_user(users["admin"]))

    assert hidden.status_code == 404
    assert hidden.json() == {
        "code": "authoring_not_found",
        "detail": "authoring resource not found",
        "current_revision_id": None,
    }
    assert owner.status_code == 200, owner.text
    assert admin.status_code == 200, admin.text
    assert owner.json() == admin.json()
    assert len(owner.json()["entries"]) == 1
    for response in (hidden, owner, admin):
        _assert_private(response)


async def test_tree_is_bounded_sorted_and_context_files_are_readable(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    (root / ".gitignore").write_text("*.scratch\n")
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    draft = await _open_draft(client, users, task)
    headers = as_user(users["contributor"])

    tree = await client.get(
        f"/drafts/{draft['draft_id']}/tree?limit=2&offset=1", headers=headers
    )
    context = await client.get(
        f"/drafts/{draft['draft_id']}/files/environment/Dockerfile",
        headers=headers,
    )
    too_large = await client.get(
        f"/drafts/{draft['draft_id']}/tree?limit=501", headers=headers
    )

    assert tree.status_code == 200, tree.text
    assert tree.json()["limit"] == 2
    assert tree.json()["offset"] == 1
    assert tree.json()["total"] >= 6
    assert len(tree.json()["entries"]) == 2
    assert [entry["path"] for entry in tree.json()["entries"]] == sorted(
        entry["path"] for entry in tree.json()["entries"]
    )
    assert context.status_code == 200, context.text
    assert context.json()["path"] == "environment/Dockerfile"
    assert context.json()["revision_id"] == draft["current"]["revision_id"]
    assert "FROM" in context.json()["content"]
    assert too_large.status_code == 422
    assert too_large.json()["code"] == "request_validation"
    for response in (tree, context, too_large):
        _assert_private(response)


async def test_revision_fenced_put_appends_and_reports_the_winning_revision(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    path = f"/drafts/{draft['draft_id']}/files/instruction.md"
    headers = as_user(users["contributor"])
    request = {
        "content": "Winner\n",
        "expected_revision_id": draft["current"]["revision_id"],
    }

    winner = await client.put(path, headers=headers, json=request)
    loser = await client.put(
        path, headers=headers, json={**request, "content": "Loser\n"}
    )
    persisted = await client.get(path, headers=headers)

    assert winner.status_code == 200, winner.text
    assert winner.json()["current"]["sequence"] == 2
    assert loser.status_code == 409
    assert loser.json() == {
        "code": "revision_conflict",
        "detail": "draft changed since it was read; reload before saving",
        "current_revision_id": winner.json()["current"]["revision_id"],
    }
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["content"] == "Winner\n"
    assert persisted.json()["revision_id"] == winner.json()["current"]["revision_id"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1
    for response in (winner, loser, persisted):
        _assert_private(response)


async def test_write_policy_refuses_context_and_noncanonical_paths_without_mutation(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    headers = as_user(users["contributor"])
    request = {
        "content": "not allowed\n",
        "expected_revision_id": draft["current"]["revision_id"],
    }

    context = await client.put(
        f"/drafts/{draft['draft_id']}/files/environment/Dockerfile",
        headers=headers,
        json=request,
    )
    traversal = await client.put(
        f"/drafts/{draft['draft_id']}/files/tests/%2E%2E/task.toml",
        headers=headers,
        json=request,
    )

    for response in (context, traversal):
        assert response.status_code == 422
        assert response.json()["code"] == "authoring_validation"
        _assert_private(response)
    current = await client.get(
        f"/drafts/{draft['draft_id']}/files/instruction.md", headers=headers
    )
    assert current.json()["revision_id"] == draft["current"]["revision_id"]


async def test_request_validation_has_a_stable_private_error_shape(
    client, users
) -> None:
    response = await client.put(
        "/drafts/not-a-uuid/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={"content": "text", "expected_revision_id": "also-not-a-uuid"},
    )

    assert response.status_code == 422
    assert response.json() == {
        "code": "request_validation",
        "detail": "request validation failed",
        "current_revision_id": None,
    }
    _assert_private(response)


async def test_unauthenticated_authoring_error_is_private(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)

    response = await client.get(
        f"/drafts/{draft['draft_id']}/tree",
        headers={"Authorization": "Bearer invalid"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "no valid identity on request"}
    assert response.headers["www-authenticate"] == "Bearer"
    _assert_private(response)


async def test_unsupported_layered_storage_returns_503_before_database_mutation(
    client, api_app, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle", layered=False)
    api_app.dependency_overrides[get_object_storage] = lambda: object()

    response = await client.post(
        f"/tasks/{task.task_id}/drafts",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 503
    assert response.json()["code"] == "layered_authoring_unavailable"
    assert response.json()["current_revision_id"] is None
    _assert_private(response)
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )


async def test_missing_file_and_hidden_write_use_private_not_found(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    owner_missing = await client.get(
        f"/drafts/{draft['draft_id']}/files/solution/missing.txt",
        headers=as_user(users["contributor"]),
    )
    hidden_write = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(users["reviewer"]),
        json={
            "content": "takeover\n",
            "expected_revision_id": draft["current"]["revision_id"],
        },
    )

    for response in (owner_missing, hidden_write):
        assert response.status_code == 404
        assert response.json()["code"] == "authoring_not_found"
        _assert_private(response)


async def test_opening_somebody_elses_task_is_hidden(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")

    response = await client.post(
        f"/tasks/{task.task_id}/drafts",
        headers=as_user(users["reviewer"]),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "authoring_not_found"
    _assert_private(response)
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0


async def test_write_schema_forbids_unknown_fields(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await _open_draft(client, users, task)
    response = await client.put(
        f"/drafts/{draft['draft_id']}/files/instruction.md",
        headers=as_user(users["contributor"]),
        json={
            "content": "text\n",
            "expected_revision_id": draft["current"]["revision_id"],
            "finalize": True,
        },
    )

    assert response.status_code == 422
    assert response.json()["code"] == "request_validation"
    _assert_private(response)
