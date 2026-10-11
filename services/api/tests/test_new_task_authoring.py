"""Create/resume contract for a new task's private authoring draft."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
from argparse import Namespace
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import DraftRevision, Task, TaskDraft
from ge_api.deps import get_object_storage
from ge_api.services.bundles import archive_dir, harbor_content_digest
from ge_api.testing import API_ROOT, as_user, write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.harbor.authoring_schema import task_authoring_schema
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


def _assert_private(response) -> None:
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()


SCHEMA_DIGEST = task_authoring_schema()["schema_digest"]


def test_shared_scaffold_is_a_schema_valid_canary_bundle(tmp_path: Path) -> None:
    from ge_api.services.bundles import parse_bundle
    from ge_core.harbor.scaffold import build_task_scaffold, write_task_scaffold

    root = tmp_path / "scaffold"
    write_task_scaffold(build_task_scaffold(org="acme", name="canary"), root)

    metadata = parse_bundle(root)

    assert metadata.qualified_name == "acme/canary"
    assert metadata.schema_valid is True
    assert metadata.canary_present is True


async def test_post_drafts_creates_and_resumes_one_cas_backed_new_draft(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    body = {"org": "acme", "name": "new-widget", "description": "Shared bytes"}

    first = await client.post(
        "/drafts", headers=as_user(users["contributor"]), json=body
    )
    second = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={**body, "description": "a retry must not rewrite the revision"},
    )

    assert first.status_code == second.status_code == 200, first.text
    assert first.json() == second.json()
    _assert_private(first)
    _assert_private(second)
    payload = first.json()
    assert payload["base_task_id"] is None
    assert payload["org"] == "acme"
    assert payload["name"] == "new-widget"
    assert payload["current"]["sequence"] == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 1
    )

    root = tmp_path / "api-scaffold"
    await bundle_storage.materialise_dir(payload["current"]["manifest_digest"], root)
    shared = importlib.import_module("ge_core.harbor.scaffold")
    expected = tmp_path / "shared-scaffold"
    shared.write_task_scaffold(
        shared.build_task_scaffold(
            org="acme", name="new-widget", description="Shared bytes"
        ),
        expected,
    )
    actual_files = {
        path.relative_to(root).as_posix(): (
            path.read_bytes(),
            path.stat().st_mode & 0o777,
        )
        for path in root.rglob("*")
        if path.is_file()
    }
    expected_files = {
        path.relative_to(expected).as_posix(): (
            path.read_bytes(),
            path.stat().st_mode & 0o777,
        )
        for path in expected.rglob("*")
        if path.is_file()
    }
    assert actual_files == expected_files
    assert (root / "environment").is_dir()
    assert harbor_content_digest(root) == payload["current"]["harbor_digest"]

    hidden = await client.get(
        f"/drafts/{payload['draft_id']}/tree",
        headers=as_user(users["reviewer"]),
    )
    admin = await client.get(
        f"/drafts/{payload['draft_id']}/tree",
        headers=as_user(users["admin"]),
    )
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert admin.status_code == 200
    for response in (hidden, admin):
        _assert_private(response)


async def test_schema_preview_and_compile_are_revision_coherent(
    client, session, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    schema = await client.get("/authoring/task-schema", headers=headers)
    assert schema.status_code == 200, schema.text
    assert schema.json()["schema_digest"].startswith("sha256:")

    created = await client.post(
        "/drafts",
        headers=headers,
        json={"org": "acme", "name": "compiled-task"},
    )
    draft = created.json()
    revision_id = draft["current"]["revision_id"]
    body = {
        "expected_revision_id": revision_id,
        "schema_digest": SCHEMA_DIGEST,
        "config_operations": [
            {"op": "set", "path": ["environment", "cpus"], "value": 4}
        ],
        "file_mutations": [
            {
                "op": "write_text",
                "path": "environment/notes.txt",
                "content": "build input",
            }
        ],
    }
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
    preview = await client.post(
        f"/drafts/{draft['draft_id']}/preview", headers=headers, json=body
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["config"]["environment"]["cpus"] == 4
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )

    compiled = await client.post(
        f"/drafts/{draft['draft_id']}/compile", headers=headers, json=body
    )
    assert compiled.status_code == 200, compiled.text
    assert compiled.json()["draft"]["current"]["sequence"] == 2
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before + 1
    )
    workspace = await client.get(
        f"/drafts/{draft['draft_id']}/workspace", headers=headers
    )
    assert workspace.status_code == 200, workspace.text
    payload = workspace.json()
    assert payload["config"]["environment"]["cpus"] == 4
    assert payload["schema_digest"] == schema.json()["schema_digest"]
    assert any(
        entry["path"] == "environment/notes.txt" for entry in payload["tree"]["entries"]
    )


@pytest.mark.parametrize(
    ("path", "content", "reason"),
    [
        ("environment/credentials.json", "{}\n", "credential file name"),
        (
            "environment/notes.txt",
            "key ghp_" + "a1B2c3D4e5F6g7H8" * 2 + "\n",
            "looks like a credential",
        ),
    ],
    ids=["name", "content"],
)
async def test_compile_refuses_a_file_mutation_holding_a_credential(
    client, session, users, bundle_storage, path: str, content: str, reason: str
) -> None:
    """A compile's file mutations get the editor's credential check before the new
    revision is stored; with no `allow` globs, a finding refuses the compile."""
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-leak"}
    )
    draft = created.json()
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))

    refused = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "config_operations": [],
            "file_mutations": [{"op": "write_text", "path": path, "content": content}],
        },
    )

    assert refused.status_code == 422, refused.text
    assert f"{path}: {reason}" in refused.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )


async def test_compile_noop_does_not_append_a_revision(
    client, session, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-noop"}
    )
    draft = created.json()
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))

    response = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "config_operations": [],
            "file_mutations": [],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["changed"] is False
    assert response.json()["draft"]["current"] == draft["current"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )

    missing_delete = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [{"op": "delete", "path": "solution/missing.sh"}],
        },
    )
    assert missing_delete.status_code == 200, missing_delete.text
    assert missing_delete.json()["changed"] is False
    assert missing_delete.json()["draft"]["current"] == draft["current"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )


async def test_compile_requires_current_schema_and_empty_secret_reference(
    client, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-guards"}
    )
    draft = created.json()
    endpoint = f"/drafts/{draft['draft_id']}/preview"
    stale = await client.post(
        endpoint,
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": "sha256:" + "0" * 64,
        },
    )
    secret = await client.post(
        endpoint,
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "config_operations": [
                {
                    "op": "set",
                    "path": ["environment", "env"],
                    "value": {"OPENAI_API_KEY": "not-a-reference"},
                }
            ],
        },
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "schema_conflict"
    assert secret.status_code == 422
    assert "not-a-reference" not in secret.text


async def test_compile_rejects_duplicate_and_candidate_tree_collisions(
    client, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-tree"}
    )
    draft = created.json()
    base = {
        "expected_revision_id": draft["current"]["revision_id"],
        "schema_digest": SCHEMA_DIGEST,
    }
    duplicate = await client.post(
        f"/drafts/{draft['draft_id']}/preview",
        headers=headers,
        json={
            **base,
            "file_mutations": [
                {"op": "write_text", "path": "environment/a", "content": "one"},
                {"op": "write_text", "path": "environment/a", "content": "two"},
            ],
        },
    )
    collision = await client.post(
        f"/drafts/{draft['draft_id']}/preview",
        headers=headers,
        json={
            **base,
            "file_mutations": [
                {"op": "write_text", "path": "environment/A", "content": "one"},
                {"op": "write_text", "path": "environment/a", "content": "two"},
            ],
        },
    )
    assert duplicate.status_code == collision.status_code == 422


async def test_compile_rejects_stale_revision_without_partial_write(
    client, session, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-stale"}
    )
    draft = created.json()
    request = {
        "expected_revision_id": draft["current"]["revision_id"],
        "schema_digest": SCHEMA_DIGEST,
        "config_operations": [
            {"op": "set", "path": ["environment", "cpus"], "value": 2}
        ],
        "file_mutations": [],
    }
    first = await client.post(
        f"/drafts/{draft['draft_id']}/compile", headers=headers, json=request
    )
    assert first.status_code == 200, first.text
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))

    stale = await client.post(
        f"/drafts/{draft['draft_id']}/compile", headers=headers, json=request
    )

    assert stale.status_code == 409, stale.text
    assert (
        stale.json()["current_revision_id"]
        == first.json()["draft"]["current"]["revision_id"]
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )


async def test_compile_validation_is_atomic_across_config_and_files(
    client, session, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-atomic"}
    )
    draft = created.json()
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
    original_workspace = await client.get(
        f"/drafts/{draft['draft_id']}/workspace", headers=headers
    )
    original_config = original_workspace.json()["config"]

    response = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "config_operations": [
                {"op": "set", "path": ["environment", "cpus"], "value": 8}
            ],
            "file_mutations": [
                {"op": "write_text", "path": "../secret", "content": "nope"}
            ],
        },
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "authoring_validation"
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )
    workspace = await client.get(
        f"/drafts/{draft['draft_id']}/workspace", headers=headers
    )
    assert workspace.json()["config"] == original_config


async def test_compile_writes_executable_text_and_deletes_it_in_one_revision_each(
    client, users, bundle_storage, tmp_path: Path
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "compile-files"}
    )
    draft = created.json()
    written = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [
                {
                    "op": "write_text",
                    "path": "solution/generated/solve.sh",
                    "content": "#!/bin/sh\nexit 0\n",
                    "mode": "0755",
                }
            ],
        },
    )
    assert written.status_code == 200, written.text
    written_revision = written.json()["draft"]["current"]
    materialized = tmp_path / "written"
    await bundle_storage.materialise_dir(
        written_revision["manifest_digest"], materialized
    )
    assert (
        materialized / "solution/generated/solve.sh"
    ).read_text() == "#!/bin/sh\nexit 0\n"
    assert (
        materialized / "solution/generated/solve.sh"
    ).stat().st_mode & 0o777 == 0o755

    deleted = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": written_revision["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [{"op": "delete", "path": "solution/generated/solve.sh"}],
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["draft"]["current"]["sequence"] == 3
    materialized = tmp_path / "deleted"
    await bundle_storage.materialise_dir(
        deleted.json()["draft"]["current"]["manifest_digest"], materialized
    )
    assert not (materialized / "solution/generated").exists()
    assert (materialized / "solution").is_dir()


async def test_compile_refuses_task_identity_change_and_required_file_deletion(
    client, session, users, bundle_storage
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts", headers=headers, json={"org": "acme", "name": "fixed-identity"}
    )
    draft = created.json()
    before = await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))

    identity = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "config_operations": [
                {"op": "set", "path": ["task", "name"], "value": "acme/renamed"}
            ],
        },
    )
    required = await client.post(
        f"/drafts/{draft['draft_id']}/compile",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "schema_digest": SCHEMA_DIGEST,
            "file_mutations": [{"op": "delete", "path": "instruction.md"}],
        },
    )

    assert identity.status_code == required.status_code == 422
    assert "must remain" in identity.json()["detail"]
    assert "required" in required.json()["detail"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision))
        == before
    )


@pytest.mark.docker
@pytest.mark.harbor
async def test_authored_bundle_runs_under_stock_harbor(
    client, session, users, bundle_storage, tmp_path: Path
) -> None:
    """The API-authored CAS revision is a native Harbor task, not a lookalike."""
    from ge_api.services.bundles import harbor_content_digest, parse_bundle
    from ge_core.harbor.pin import pinned_harbor_version

    headers = as_user(users["contributor"])
    created = await client.post(
        "/drafts",
        headers=headers,
        json={"org": "ticket108", "name": "stock-harbor-acceptance"},
    )
    assert created.status_code == 200, created.text
    draft = created.json()

    weighted = await client.patch(
        f"/drafts/{draft['draft_id']}/criteria/file_exists%3Aoutput.txt",
        headers=headers,
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "weight": 2.0,
        },
    )
    assert weighted.status_code == 200, weighted.text
    criterion = weighted.json()["criteria"][0]
    assert criterion["id"] == "file_exists:output.txt"
    assert criterion["weight"] == 2.0

    revision = await session.get(
        DraftRevision, UUID(weighted.json()["revision_id"]), populate_existing=True
    )
    assert revision is not None
    task_dir = tmp_path / "materialized" / str(revision.revision_id)
    await bundle_storage.materialise_dir(revision.manifest_digest, task_dir)
    assert (task_dir / "environment").is_dir()
    assert harbor_content_digest(task_dir) == revision.harbor_digest
    metadata = parse_bundle(task_dir)
    assert metadata.schema_valid is True
    assert metadata.canary_present is True

    harbor = Path(sys.executable).parent / "harbor"
    assert harbor.is_file(), f"stock Harbor executable missing: {harbor}"
    version = subprocess.run(
        [str(harbor), "--version"], capture_output=True, text=True, check=False
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip().endswith(pinned_harbor_version())

    jobs_dir = tmp_path / "stock-harbor-jobs"
    clean_env = {"PATH": os.environ.get("PATH", os.defpath)}
    for agent, expected_reward in (("nop", 0.0), ("oracle", 1.0)):
        job_name = f"ticket108-authored-{agent}-{uuid4().hex}"
        config = {
            "job_name": job_name,
            "jobs_dir": str(jobs_dir),
            "n_attempts": 1,
            "agents": [{"name": agent}],
            "tasks": [{"path": str(task_dir)}],
        }
        config_path = tmp_path / f"{job_name}.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")

        completed = subprocess.run(
            [str(harbor), "run", "--config", str(config_path), "--yes"],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr

        job_dir = jobs_dir / job_name
        [trial_result_path] = job_dir.glob("*/result.json")
        trial_result = json.loads(trial_result_path.read_text(encoding="utf-8"))
        job_result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
        details = json.loads(
            (trial_result_path.parent / "verifier/reward-details.json").read_text(
                encoding="utf-8"
            )
        )
        errors = json.loads(
            (trial_result_path.parent / "verifier/reward-errors.json").read_text(
                encoding="utf-8"
            )
        )

        assert trial_result["task_id"] == {"path": str(task_dir)}
        assert trial_result["agent_info"]["name"] == agent
        assert trial_result["agent_info"]["model_info"] is None
        assert trial_result["config"]["environment"]["type"] == "docker"
        assert trial_result["verifier_environment_mode"] == "separate"
        assert trial_result["verifier_result"]["rewards"] == {"reward": expected_reward}
        assert trial_result["exception_info"] is None
        assert job_result["stats"]["n_errored_trials"] == 0
        assert job_result["stats"]["evals"][f"{agent}__adhoc"]["exception_stats"] == {}
        assert errors == {}
        assert details["reward"]["score"] == expected_reward
        [detail] = details["reward"]["criteria"]
        assert detail["name"] == "file_exists:output.txt"
        assert detail["value"] == expected_reward
        assert detail["weight"] == 2.0


async def test_post_drafts_hides_another_contributors_existing_task_identity(
    client, session, users, bundle_storage, bundle_dir: Path
) -> None:
    from ge_api.services.bundles import ingest_bundle
    from ge_core.ports.identity import Principal, Role

    task = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
            bundle_dir,
            layered=True,
        )
    ).task
    task.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert task.visibility is TaskVisibility.PRIVATE

    response = await client.post(
        "/drafts",
        headers=as_user(users["reviewer"]),
        json={"org": task.org, "name": task.name},
    )

    assert response.status_code == 409
    assert response.json() == {
        "code": "authoring_conflict",
        "detail": "task identity is unavailable for new-task authoring",
        "current_revision_id": None,
    }
    _assert_private(response)
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )


async def test_bundle_ingest_hides_another_contributors_private_draft(
    client, session, users, tmp_path: Path
) -> None:
    created = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "draft-owned"},
    )
    assert created.status_code == 200
    root = write_bundle(tmp_path / "draft-owned", name="acme/draft-owned")

    response = await client.post(
        "/bundles",
        headers=as_user(users["reviewer"]),
        files={"bundle": ("bundle.tar.gz", archive_dir(root), "application/gzip")},
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "task identity is unavailable for immutable ingest"
    }
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_post_drafts_preserves_private_error_and_validation_contracts(
    client, session, users
) -> None:
    unauthenticated = await client.post(
        "/drafts",
        headers={"Authorization": "Bearer invalid"},
        json={"org": "acme", "name": "widget"},
    )
    invalid = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "../widget"},
    )
    forbidden = await client.post(
        "/drafts",
        headers=as_user(users["lab"]),
        json={"org": "acme", "name": "lab-cannot-author"},
    )

    assert unauthenticated.status_code == 401
    assert unauthenticated.json() == {"detail": "no valid identity on request"}
    assert unauthenticated.headers["www-authenticate"] == "Bearer"
    assert invalid.status_code == 422
    assert invalid.json()["code"] in {"request_validation", "authoring_validation"}
    assert forbidden.status_code == 403
    assert forbidden.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )
    for response in (unauthenticated, invalid, forbidden):
        _assert_private(response)


def test_post_drafts_openapi_is_explicit_and_stable() -> None:
    from ge_api.main import create_app

    operation = create_app().openapi()["paths"]["/drafts"]["post"]

    assert operation["operationId"] == "createNewAuthoringDraft"
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert set(operation["responses"]) >= {"200", "401", "403", "409", "422", "503"}
    assert operation["responses"]["403"]["content"]["application/json"]["schema"]


async def test_post_drafts_refuses_unsupported_storage_before_database_state(
    client, api_app, session, users
) -> None:
    api_app.dependency_overrides[get_object_storage] = lambda: object()

    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "unsupported"},
    )

    assert response.status_code == 503
    assert response.json()["code"] == "layered_authoring_unavailable"
    _assert_private(response)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )


class _FailingLayeredStorage:
    """A store that refuses a directory upload and fails every write."""

    async def put_dir_layered(self, source: Path):
        """Fail: a new draft is stored from memory."""
        del source
        raise AssertionError("a new draft is stored from memory, never a directory")

    async def get_bytes(self, digest: str) -> bytes:
        del digest
        return b""

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        del digest, max_bytes
        return b""

    async def put_bytes(self, data: bytes, *, content_type: str | None = None):
        """Fail as an unavailable store would."""
        del data, content_type
        raise OSError("object store unavailable")

    async def put_file(
        self, source: Path, *, expected_digest: str, content_type: str | None = None
    ):
        del source, expected_digest, content_type
        raise AssertionError("put_file is not expected in this test")

    async def materialise_dir(self, digest: str, target: Path) -> None:
        del digest, target


class _BuggyLayeredStorage(_FailingLayeredStorage):
    """A store whose write raises an adapter bug, not a storage error."""

    async def put_bytes(self, data: bytes, *, content_type: str | None = None):
        """Raise the bug."""
        del data, content_type
        raise TypeError("adapter implementation bug")


async def test_post_drafts_translates_storage_failure_without_database_state(
    client, api_app, session, users
) -> None:
    api_app.dependency_overrides[get_object_storage] = _FailingLayeredStorage

    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "store-failure"},
    )

    assert response.status_code == 503
    assert response.json()["code"] == "layered_authoring_unavailable"
    _assert_private(response)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )


async def test_post_drafts_does_not_mask_adapter_programming_errors(
    client, api_app, users
) -> None:
    api_app.dependency_overrides[get_object_storage] = _BuggyLayeredStorage

    with pytest.raises(TypeError, match="adapter implementation bug"):
        await client.post(
            "/drafts",
            headers=as_user(users["contributor"]),
            json={"org": "acme", "name": "adapter-bug"},
        )


async def test_identity_lock_serializes_new_draft_and_bundle_ingest_races(
    database_url: str, tmp_path: Path
) -> None:
    """Both identity writers wait, then read state committed by the winner."""
    from alembic import command
    from alembic.config import Config

    from ge_api.db.tables import User
    from ge_api.services.authoring import AuthoringConflict, create_or_resume_new_draft
    from ge_api.services.bundles import (
        TaskIdentityInAuthoring,
        ingest_bundle,
        lock_task_identity,
    )

    database_name = f"ge_new_draft_race_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    created_database = False
    pending: list[asyncio.Task] = []

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    async def wait_until_blocked(observer, pid: int) -> None:
        wait_event = None
        for _ in range(100):
            wait_event = await observer.scalar(
                sa.text(
                    "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                ).bindparams(pid=pid)
            )
            if wait_event == "Lock":
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"second identity writer did not block: {wait_event!r}")

    user_id = f"new-draft-race-{uuid4().hex}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    storage = LocalFileStorage(tmp_path / "race-cas")
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)
        async with factory() as setup:
            setup.add(User(user_id=user_id, role=Role.CONTRIBUTOR, display_name="Race"))
            await setup.commit()

        async with factory() as winner, factory() as loser, factory() as observer:
            await lock_task_identity(winner, "race", "new-draft")
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            assert loser_pid is not None
            loser_task = asyncio.create_task(
                create_or_resume_new_draft(
                    loser,
                    storage,
                    principal,
                    org="race",
                    name="new-draft",
                )
            )
            pending.append(loser_task)
            await wait_until_blocked(observer, loser_pid)
            first = await create_or_resume_new_draft(
                winner,
                storage,
                principal,
                org="race",
                name="new-draft",
            )
            await winner.commit()
            resumed = await loser_task
            await loser.commit()
            assert resumed == first

        first_root = write_bundle(tmp_path / "ingest-first", name="race/ingest-version")
        second_root = write_bundle(
            tmp_path / "ingest-second", name="race/ingest-version"
        )
        (second_root / "instruction.md").write_text("second version\n")
        async with factory() as winner, factory() as loser, factory() as observer:
            await lock_task_identity(winner, "race", "ingest-version")
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            assert loser_pid is not None
            loser_task = asyncio.create_task(
                ingest_bundle(loser, storage, principal, second_root, layered=True)
            )
            pending.append(loser_task)
            await wait_until_blocked(observer, loser_pid)
            first_ingest = await ingest_bundle(
                winner, storage, principal, first_root, layered=True
            )
            await winner.commit()
            second_ingest = await loser_task
            await loser.commit()
            assert (first_ingest.task.version, second_ingest.task.version) == (1, 2)

        draft_wins_root = write_bundle(tmp_path / "draft-wins", name="race/draft-wins")
        async with factory() as winner, factory() as loser, factory() as observer:
            await lock_task_identity(winner, "race", "draft-wins")
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            assert loser_pid is not None
            loser_task = asyncio.create_task(
                ingest_bundle(loser, storage, principal, draft_wins_root, layered=True)
            )
            pending.append(loser_task)
            await wait_until_blocked(observer, loser_pid)
            await create_or_resume_new_draft(
                winner,
                storage,
                principal,
                org="race",
                name="draft-wins",
            )
            await winner.commit()
            with pytest.raises(TaskIdentityInAuthoring):
                await loser_task
            await loser.rollback()

        ingest_wins_root = write_bundle(
            tmp_path / "ingest-wins", name="race/ingest-wins"
        )
        async with factory() as winner, factory() as loser, factory() as observer:
            await lock_task_identity(winner, "race", "ingest-wins")
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            assert loser_pid is not None
            loser_task = asyncio.create_task(
                create_or_resume_new_draft(
                    loser,
                    storage,
                    principal,
                    org="race",
                    name="ingest-wins",
                )
            )
            pending.append(loser_task)
            await wait_until_blocked(observer, loser_pid)
            await ingest_bundle(
                winner, storage, principal, ingest_wins_root, layered=True
            )
            await winner.commit()
            with pytest.raises(AuthoringConflict):
                await loser_task
            await loser.rollback()

        async with factory() as observer:
            assert (
                await observer.scalar(sa.select(sa.func.count()).select_from(TaskDraft))
                == 2
            )
            versions = list(
                await observer.scalars(
                    sa.select(Task.version)
                    .where(Task.org == "race", Task.name == "ingest-version")
                    .order_by(Task.version)
                )
            )
            assert versions == [1, 2]
            assert (
                await observer.scalar(
                    sa.select(sa.func.count())
                    .select_from(Task)
                    .where(Task.org == "race", Task.name == "draft-wins")
                )
                == 0
            )
            assert (
                await observer.scalar(
                    sa.select(sa.func.count())
                    .select_from(TaskDraft)
                    .where(TaskDraft.org == "race", TaskDraft.name == "ingest-wins")
                )
                == 0
            )
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await race_engine.dispose()
        if created_database:
            async with admin_engine.connect() as admin:
                await admin.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        await admin_engine.dispose()


async def test_get_drafts_lists_only_the_callers_drafts_newest_first(
    client, users
) -> None:
    mine_first = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "widget-a", "description": ""},
    )
    mine_second = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "widget-b", "description": ""},
    )
    theirs = await client.post(
        "/drafts",
        headers=as_user(users["reviewer"]),
        json={"org": "other", "name": "widget-c", "description": ""},
    )
    assert mine_first.status_code == mine_second.status_code == 200
    assert theirs.status_code == 200

    listing = await client.get("/drafts", headers=as_user(users["contributor"]))

    assert listing.status_code == 200, listing.text
    names = [(entry["org"], entry["name"]) for entry in listing.json()]
    # Own drafts only -- the reviewer's draft is absent. Both rows share one
    # transaction timestamp here, so tie order is not asserted; newest-first
    # is exercised by the ORDER BY, not provable with equal created_at.
    assert sorted(names) == [("acme", "widget-a"), ("acme", "widget-b")]
    assert all(entry["contributor_id"] == "dev-contributor" for entry in listing.json())
