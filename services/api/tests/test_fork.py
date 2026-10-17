"""Public fork-to-learn contracts for ticket 109."""

from __future__ import annotations

import asyncio
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import (
    DraftRevision,
    DraftRevisionGateResult,
    Task,
    TaskDraft,
    User,
)
from ge_api.deps import get_object_storage
from ge_api.services import draft_workspace as draft_workspace_service
from ge_api.services.authoring import create_or_resume_fork_draft
from ge_api.services.bundles import (
    harbor_content_digest,
    ingest_bundle,
    lock_task_identity,
)
from ge_api.services.forks import fork_task
from ge_api.services.orgs import fork_org
from ge_api.testing import API_ROOT, as_user, write_bundle
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def test_fork_of_a_listed_task_is_a_private_caller_owned_draft(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    parent_owner = Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR)
    parent_root = write_bundle(tmp_path / "parent", name="acme/proven-widget")
    rubric = parent_root / "tests" / "quality" / "rubric.toml"
    rubric.parent.mkdir(parents=True)
    rubric.write_text(
        """[judge]
judge = "claude-code"

[[criterion]]
id = "quality"
description = "Output is correct"
"""
    )
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            parent_owner,
            parent_root,
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()

    response = await client.post(
        f"/tasks/{parent.task_id}/fork",
        headers=as_user(users["contributor"]),
        json={"name": "learned-widget"},
    )

    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    payload = response.json()
    assert payload["base_task_id"] is None
    assert payload["forked_from_digest"] == parent.digest
    assert payload["contributor_id"] == users["contributor"]
    # Not a member of the parent's claimed org, so the fork lands in the caller's own.
    assert payload["org"] == users["contributor"]
    assert payload["name"] == "learned-widget"
    assert payload["state"] == "draft"
    assert payload["current"]["sequence"] == 1
    assert payload["current"]["harbor_digest"] != parent.digest
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 1
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count()).select_from(DraftRevisionGateResult)
        )
        == 0
    )

    fork_root = tmp_path / "fork"
    await bundle_storage.materialise_dir(
        payload["current"]["manifest_digest"], fork_root
    )
    assert harbor_content_digest(fork_root) == payload["current"]["harbor_digest"]
    parent_files = {
        path.relative_to(parent_root).as_posix(): path.read_bytes()
        for path in parent_root.rglob("*")
        if path.is_file()
    }
    fork_files = {
        path.relative_to(fork_root).as_posix(): path.read_bytes()
        for path in fork_root.rglob("*")
        if path.is_file()
    }
    assert parent_files.keys() == fork_files.keys()
    assert {
        path for path in parent_files if parent_files[path] != fork_files[path]
    } == {"task.toml"}
    assert (
        f'name = "{users["contributor"]}/learned-widget"'.encode()
        in fork_files["task.toml"]
    )

    # Comparison reads one coherent current revision rather than racing four
    # independently fetched draft resources. The parent id is disclosed only
    # after the server applies the ordinary task visibility predicate.
    workspace = await client.get(
        f"/drafts/{payload['draft_id']}/workspace",
        headers=as_user(users["contributor"]),
    )
    hidden = await client.get(
        f"/drafts/{payload['draft_id']}/workspace",
        headers=as_user(users["reviewer"]),
    )

    assert workspace.status_code == 200, workspace.text
    assert workspace.headers["cache-control"] == "private, no-store"
    snapshot = workspace.json()
    assert snapshot["draft"] == payload
    assert snapshot["revision_id"] == payload["current"]["revision_id"]
    assert snapshot["forked_from_digest"] == parent.digest
    assert snapshot["parent_task_id"] == str(parent.task_id)
    assert snapshot["harbor_digest"] != parent.digest
    assert snapshot["instruction"] == (parent_root / "instruction.md").read_text()
    assert f'name = "{users["contributor"]}/learned-widget"' in snapshot["task_toml"]
    assert snapshot["app_slugs"] == ["sheets"]
    assert snapshot["criteria"]["criteria"]
    assert snapshot["validity_gate"] is None
    assert snapshot["estimated_usd"] == 0.5
    assert snapshot["active_job_id"] is None
    assert snapshot["active_job_status"] is None
    assert snapshot["active_live_trial_ids"] == []
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"

    parent.visibility = TaskVisibility.PRIVATE
    await session.flush()
    hidden_parent = await client.get(
        f"/drafts/{payload['draft_id']}/workspace",
        headers=as_user(users["contributor"]),
    )
    assert hidden_parent.status_code == 200
    assert hidden_parent.json()["parent_task_id"] is None


async def test_draft_workspace_reads_near_limit_concurrently_and_refuses_overflow(
    api_app,
    client,
    monkeypatch,
    users,
    bundle_storage,
) -> None:
    """Draft workspace reads near limit concurrently and refuses overflow."""
    draft = (
        await client.post(
            "/drafts",
            headers=as_user(users["contributor"]),
            json={"org": "acme", "name": "bounded-comparison"},
        )
    ).json()
    for index in range(4):
        response = await client.put(
            f"/drafts/{draft['draft_id']}/files/tests/d{index}/rubric.toml",
            headers=as_user(users["contributor"]),
            json={
                "expected_revision_id": draft["current"]["revision_id"],
                "content": (
                    '[judge]\njudge = "claude-code"\n\n'
                    f'[[criterion]]\nid = "criterion-{index}"\n'
                    f'description = "Criterion {index}"\n'
                ),
            },
        )
        assert response.status_code == 200, response.text
        draft = response.json()

    class _ObservedStorage:
        """The real store, counting concurrent reads."""

        active = 0
        peak = 0
        reads = 0
        digests: list[str] = []

        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Read through, tracking how many reads overlap."""
            if max_bytes == 1:
                return await bundle_storage.get_prefix(digest, max_bytes)
            self.reads += 1
            self.digests.append(digest)
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.01)
                return await bundle_storage.get_prefix(digest, max_bytes)
            finally:
                self.active -= 1

    observed = _ObservedStorage()
    api_app.dependency_overrides[get_object_storage] = lambda: observed
    monkeypatch.setattr(
        draft_workspace_service, "MAX_CRITERION_FILES", 4, raising=False
    )
    path = f"/drafts/{draft['draft_id']}/workspace"

    near_limit = await client.get(path, headers=as_user(users["contributor"]))

    assert near_limit.status_code == 200, near_limit.text
    assert len(near_limit.json()["criteria"]["criteria"]) == 4
    assert 1 < observed.peak <= 8
    assert observed.digests.count(draft["current"]["manifest_digest"]) == 1

    fifth = await client.put(
        f"/drafts/{draft['draft_id']}/files/tests/d4/rubric.toml",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "content": (
                '[judge]\njudge = "claude-code"\n\n'
                '[[criterion]]\nid = "criterion-4"\n'
                'description = "Criterion 4"\n'
            ),
        },
    )
    assert fifth.status_code == 200, fifth.text
    observed.reads = 0

    overflow = await client.get(path, headers=as_user(users["contributor"]))

    assert overflow.status_code == 422
    assert overflow.json()["detail"] == "task has too many criterion files"
    assert observed.reads == 1  # manifest only; no blob fan-out after refusal


async def test_draft_workspace_storage_failure_is_private_categorical_and_read_only(
    api_app,
    client,
    session,
    users,
    bundle_storage,
) -> None:
    """Draft workspace storage failure is private categorical and read only."""
    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "unavailable-comparison"},
    )
    assert response.status_code == 200, response.text
    draft_id = response.json()["draft_id"]
    before = (
        await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)),
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)),
    )

    class _UnavailableStorage:
        """A store whose every read fails."""

        reads = 0

        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Fail as an unreachable bucket would."""
            del digest, max_bytes
            self.reads += 1
            raise FileNotFoundError("secret object-store bucket path")

    unavailable = _UnavailableStorage()
    api_app.dependency_overrides[get_object_storage] = lambda: unavailable
    path = f"/drafts/{draft_id}/workspace"

    hidden = await client.get(path, headers=as_user(users["reviewer"]))
    owner = await client.get(path, headers=as_user(users["contributor"]))

    assert hidden.status_code == 404
    assert owner.status_code == 503
    assert owner.json() == {
        "code": "layered_authoring_unavailable",
        "detail": "draft workspace storage is unavailable",
        "current_revision_id": None,
    }
    assert "secret" not in owner.text
    assert unavailable.reads == 1
    after = (
        await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)),
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)),
    )
    assert after == before


async def test_fork_is_idempotent_private_and_source_exact(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    owner = Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR)
    first_parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            owner,
            write_bundle(tmp_path / "first-parent", name="acme/first-parent"),
            layered=True,
        )
    ).task
    second_parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            owner,
            write_bundle(tmp_path / "second-parent", name="acme/second-parent"),
            layered=True,
        )
    ).task
    for parent in (first_parent, second_parent):
        parent.state = ReviewState.ACCEPTED
        parent.visibility = TaskVisibility.LISTED
    await session.flush()

    path = f"/tasks/{first_parent.task_id}/fork"
    first = await client.post(
        path,
        headers=as_user(users["contributor"]),
        json={"name": "private-study"},
    )
    retry = await client.post(
        path,
        headers=as_user(users["contributor"]),
        json={"name": "private-study"},
    )
    conflict = await client.post(
        f"/tasks/{second_parent.task_id}/fork",
        headers=as_user(users["contributor"]),
        json={"name": "private-study"},
    )
    wrong_creator = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "acme", "name": "private-study"},
    )
    hidden = await client.get(
        f"/drafts/{first.json()['draft_id']}", headers=as_user(users["reviewer"])
    )

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json() == first.json()
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "authoring_conflict"
    assert wrong_creator.status_code == 409
    assert wrong_creator.json()["code"] == "authoring_conflict"
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 1
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 1
    )


async def test_parent_owner_and_admin_can_list_exact_fork_lineage(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "lineage-parent", name="acme/lineage-parent"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()
    created = await client.post(
        f"/tasks/{parent.task_id}/fork",
        headers=as_user(users["contributor"]),
        json={"name": "lineage-fork"},
    )
    assert created.status_code == 201

    path = f"/tasks/{parent.task_id}/forks"
    owner = await client.get(path, headers=as_user(users["reviewer"]))
    admin = await client.get(path, headers=as_user(users["admin"]))
    hidden = await client.get(path, headers=as_user(users["contributor"]))

    admin_expected = {
        "parent_task_id": str(parent.task_id),
        "parent_digest": parent.digest,
        "drafts": [
            {
                "draft_id": created.json()["draft_id"],
                "contributor_id": users["contributor"],
                "org": users["contributor"],
                "name": "lineage-fork",
                "current_revision_id": created.json()["current"]["revision_id"],
            }
        ],
        "tasks": [],
    }
    assert owner.status_code == admin.status_code == 200
    assert owner.json() == {**admin_expected, "drafts": []}
    assert admin.json() == admin_expected
    assert hidden.status_code == 404
    for response in (owner, admin, hidden):
        assert response.headers["cache-control"] == "private, no-store"


def test_fork_openapi_pins_create_and_lineage_reads(api_app) -> None:
    openapi = api_app.openapi()
    create = openapi["paths"]["/tasks/{task_id}/fork"]["post"]
    lineage = openapi["paths"]["/tasks/{task_id}/forks"]["get"]
    workspace = openapi["paths"]["/drafts/{draft_id}/workspace"]["get"]

    assert create["operationId"] == "forkAuthoringDraft"
    assert lineage["operationId"] == "readTaskForks"
    assert create["responses"]["201"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/AuthoringDraftDetailRead"
    }
    assert lineage["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TaskForkLineageRead"
    }
    assert workspace["operationId"] == "readDraftWorkspace"
    assert workspace["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DraftWorkspaceRead"
    }
    assert "409" in workspace["responses"]
    assert "503" in workspace["responses"]


async def test_hidden_or_corrupt_parent_never_creates_a_fork_draft(
    api_app,
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """Hidden or corrupt parent never creates a fork draft."""
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "private-parent", name="acme/private-parent"),
            layered=True,
        )
    ).task
    parent.visibility = TaskVisibility.PRIVATE
    await session.flush()

    hidden = await client.post(
        f"/tasks/{parent.task_id}/fork",
        headers=as_user(users["contributor"]),
        json={"name": "must-not-exist"},
    )
    assert hidden.status_code == 404
    assert hidden.json()["code"] == "authoring_not_found"
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0

    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    await session.flush()

    class _CorruptingStorage:
        """The real store, with each file's bytes replaced on read."""

        def __getattr__(self, name: str):
            return getattr(bundle_storage, name)

        async def put_dir_layered(self, source: Path):
            return await bundle_storage.put_dir_layered(source)

        async def put_file(
            self,
            source: Path,
            *,
            expected_digest: str,
            content_type: str | None = None,
        ):
            del source, expected_digest, content_type
            raise AssertionError("put_file is not expected in this test")

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Return manifests as stored and other objects corrupted."""
            data = await bundle_storage.get_prefix(digest, max_bytes)
            if max_bytes == 1 or data.startswith(b"{"):
                return data
            return b"corrupted after storage\n"

    api_app.dependency_overrides[get_object_storage] = _CorruptingStorage
    try:
        corrupt = await client.post(
            f"/tasks/{parent.task_id}/fork",
            headers=as_user(users["contributor"]),
            json={"name": "must-not-exist"},
        )
    finally:
        api_app.dependency_overrides[get_object_storage] = lambda: bundle_storage

    assert corrupt.status_code == 422, corrupt.text
    assert corrupt.json()["code"] == "authoring_validation"
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(DraftRevision)) == 0
    )


async def test_fork_lineage_is_database_bound_to_one_real_parent_subject(
    client,
    session,
    users,
    bundle_storage,
    tmp_path: Path,
) -> None:
    parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "bound-parent", name="acme/bound-parent"),
            layered=True,
        )
    ).task
    parent.state = ReviewState.ACCEPTED
    parent.visibility = TaskVisibility.LISTED
    alternate_parent = (
        await ingest_bundle(
            session,
            bundle_storage,
            Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
            write_bundle(tmp_path / "alternate-parent", name="acme/alternate-parent"),
            layered=True,
        )
    ).task
    await session.flush()
    created = await client.post(
        f"/tasks/{parent.task_id}/fork",
        headers=as_user(users["contributor"]),
        json={"name": "bound-fork"},
    )
    assert created.status_code == 201
    draft_id = created.json()["draft_id"]

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .values(forked_from_digest="sha256:" + "0" * 64)
            )
            await session.flush()

    direct = await fork_task(
        session,
        bundle_storage,
        Principal(user_id=users["reviewer"], role=Role.CONTRIBUTOR),
        parent,
        name="direct-bound",
    )
    for replacement in (alternate_parent.digest, None):
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    sa.update(Task)
                    .where(Task.task_id == direct.task.task_id)
                    .values(forked_from_digest=replacement)
                )
                await session.flush()

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .values(forked_from_digest=alternate_parent.digest)
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .values(forked_from_digest=None)
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                sa.update(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .values(base_task_id=parent.task_id)
            )
            await session.flush()


async def test_two_sessions_serialize_one_fork_identity(
    database_url: str,
    bundle_storage,
    tmp_path: Path,
) -> None:
    """The advisory identity lock makes concurrent retries one exact draft."""
    from alembic import command
    from alembic.config import Config

    database_name = f"ge_fork_race_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    loser_task = None
    created_database = False

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    owner_id = f"fork-parent-{uuid4().hex}"
    learner_id = f"fork-learner-{uuid4().hex}"
    owner = Principal(user_id=owner_id, role=Role.CONTRIBUTOR)
    learner = Principal(user_id=learner_id, role=Role.CONTRIBUTOR)
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)
        async with factory() as setup:
            setup.add_all(
                [
                    User(user_id=owner_id, role=Role.CONTRIBUTOR),
                    User(user_id=learner_id, role=Role.CONTRIBUTOR),
                ]
            )
            await setup.flush()
            parent = (
                await ingest_bundle(
                    setup,
                    bundle_storage,
                    owner,
                    write_bundle(tmp_path / "race-parent", name="race/fork-parent"),
                    layered=True,
                )
            ).task
            parent.state = ReviewState.ACCEPTED
            parent.visibility = TaskVisibility.LISTED
            parent_id = parent.task_id
            await setup.commit()

        async with factory() as winner, factory() as loser, factory() as observer:
            destination_org = await fork_org(winner, learner_id, "race")
            for identity in sorted(
                {("race", "fork-parent"), (destination_org, "fork-study")}
            ):
                await lock_task_identity(winner, *identity)
            await winner.execute(
                sa.select(Task).where(Task.task_id == parent_id).with_for_update()
            )
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            loser_task = asyncio.create_task(
                create_or_resume_fork_draft(
                    loser,
                    bundle_storage,
                    learner,
                    parent_id,
                    name="fork-study",
                )
            )
            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=loser_pid)
                )
                if wait_event == "Lock":
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "concurrent fork never waited on identity lock"

            winner_result = await create_or_resume_fork_draft(
                winner,
                bundle_storage,
                learner,
                parent_id,
                name="fork-study",
            )
            await winner.commit()
            loser_result = await asyncio.wait_for(loser_task, timeout=2)
            await loser.commit()
            assert winner_result.created is True
            assert loser_result.created is False
            assert loser_result.draft.draft_id == winner_result.draft.draft_id
            assert (
                loser_result.draft.current_revision_id
                == winner_result.draft.current_revision_id
            )
            assert (
                await observer.scalar(sa.select(sa.func.count()).select_from(TaskDraft))
                == 1
            )
    finally:
        if loser_task is not None and not loser_task.done():
            loser_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await loser_task
        await race_engine.dispose()
        if created_database:
            async with admin_engine.connect() as admin:
                for _ in range(100):
                    connections = await admin.scalar(
                        sa.text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = :name"
                        ).bindparams(name=database_name)
                    )
                    if not connections:
                        break
                    await asyncio.sleep(0.01)
                assert not connections, (
                    f"connections to disposable database {database_name} did not close"
                )
                await admin.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        await admin_engine.dispose()
