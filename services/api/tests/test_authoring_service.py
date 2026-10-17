"""Direct contract for immutable, bundle-native draft authoring.

These tests deliberately stop below HTTP.  The service owns authorization,
path policy, optimistic concurrency, and the database/CAS transaction shape;
routes added later must only translate this domain contract.
"""

from __future__ import annotations

import asyncio
from argparse import Namespace
from contextlib import suppress
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ge_api.db.tables import (
    DraftRevision,
    Task,
    TaskDraft,
    TaskShare,
    User,
)
from ge_api.services.authoring import (
    MAX_FILE_BYTES,
    AuthoringConflict,
    AuthoringNotFound,
    AuthoringStorageUnavailable,
    AuthoringValidationError,
    create_or_resume_draft,
    get_draft,
    list_draft_tree,
    read_draft_file,
    revert_draft,
    write_draft_file,
)
from ge_api.services.bundles import (
    harbor_content_digest,
    ingest_bundle,
    lock_task_identity,
)
from ge_api.services.visibility import revoke_share
from ge_api.testing import API_ROOT, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
OTHER = Principal(user_id="dev-reviewer", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="dev-admin", role=Role.ADMIN)


async def _seed_task(session, storage, root: Path, *, name: str = "acme/widget"):
    task = (
        await ingest_bundle(
            session,
            storage,
            OWNER,
            write_bundle(root, name=name),
            layered=True,
        )
    ).task
    await session.flush()
    return task


async def _revision_count(session, draft_id) -> int:
    return int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft_id)
        )
        or 0
    )


async def _digests(storage) -> set[str]:
    return {digest async for digest in storage.iter_digests()}


async def test_create_resumes_one_draft_for_the_exact_current_owned_task_version(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    first = await _seed_task(session, bundle_storage, tmp_path / "v1")
    second_root = write_bundle(tmp_path / "v2")
    (second_root / "instruction.md").write_text("second version\n")
    second = (
        await ingest_bundle(session, bundle_storage, OWNER, second_root, layered=True)
    ).task

    with pytest.raises(AuthoringConflict):
        await create_or_resume_draft(session, bundle_storage, OWNER, first.task_id)

    created = await create_or_resume_draft(
        session, bundle_storage, OWNER, second.task_id
    )
    resumed = await create_or_resume_draft(
        session, bundle_storage, OWNER, second.task_id
    )

    assert resumed.draft_id == created.draft_id
    assert resumed.current_revision_id == created.current_revision_id
    assert resumed.base_task_id == second.task_id
    assert resumed.manifest_digest == second.archive_digest
    assert resumed.harbor_digest == second.digest
    assert await _revision_count(session, created.draft_id) == 1


async def test_create_refuses_a_task_owned_by_somebody_else(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")

    with pytest.raises(AuthoringNotFound):
        await create_or_resume_draft(session, bundle_storage, OTHER, task.task_id)

    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0


async def test_drafts_are_private_to_the_owner_but_admins_may_operate_them(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    for operation in (
        lambda: get_draft(session, OTHER, draft.draft_id),
        lambda: list_draft_tree(session, bundle_storage, OTHER, draft.draft_id),
        lambda: read_draft_file(
            session, bundle_storage, OTHER, draft.draft_id, "instruction.md"
        ),
        lambda: write_draft_file(
            session,
            bundle_storage,
            OTHER,
            draft.draft_id,
            "instruction.md",
            "intrusion\n",
            expected_revision=draft.current_revision_id,
        ),
        lambda: revert_draft(
            session,
            bundle_storage,
            OTHER,
            draft.draft_id,
            draft.current_revision_id,
            expected_revision=draft.current_revision_id,
        ),
    ):
        with pytest.raises(AuthoringNotFound):
            await operation()

    assert (await get_draft(session, ADMIN, draft.draft_id)).draft_id == draft.draft_id
    assert await read_draft_file(
        session, bundle_storage, ADMIN, draft.draft_id, "instruction.md"
    )


async def test_tree_is_sorted_and_read_browses_canonical_bundle_text(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    (root / ".gitignore").write_text("solution/ignored.txt\n")
    (root / "solution" / "ignored.txt").write_text("secret scratch\n")
    (root / "notes.txt").write_text("outside Harbor's task surface\n")
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    tree = await list_draft_tree(session, bundle_storage, OWNER, draft.draft_id)

    assert [entry.path for entry in tree] == sorted(entry.path for entry in tree)
    assert {
        "environment/Dockerfile",
        "instruction.md",
        "solution/solve.sh",
        "task.toml",
        "tests/test.sh",
    } <= {entry.path for entry in tree}
    instruction = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "instruction.md"
    )
    assert instruction.path == "instruction.md"
    assert "t-bench-canary" in instruction.content
    assert instruction.revision_id == draft.current_revision_id
    dockerfile = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "environment/Dockerfile"
    )
    assert dockerfile.path == "environment/Dockerfile"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/instruction.md",
        "../instruction.md",
        "./instruction.md",
        "environment//Dockerfile",
        "environment/../instruction.md",
        r"environment\Dockerfile",
        "tests/nul\x00.py",
        "tests/" + "x" * 256,
        "tests/" + "/".join(["segment"] * 130),
        "tests/lone-surrogate-\ud800.py",
        "environment",
    ],
    ids=[
        "empty",
        "absolute",
        "parent-traversal",
        "current-directory",
        "empty-segment",
        "embedded-parent-traversal",
        "backslash",
        "nul",
        "segment-exceeds-255-bytes",
        "path-exceeds-1024-bytes",
        "lone-surrogate",
        "directory",
    ],
)
async def test_read_and_write_reject_noncanonical_paths(
    session, users, bundle_storage, tmp_path: Path, path: str
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    before_objects = await _digests(bundle_storage)

    with pytest.raises(AuthoringValidationError):
        await read_draft_file(session, bundle_storage, OWNER, draft.draft_id, path)
    with pytest.raises(AuthoringValidationError):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            path,
            "content\n",
            expected_revision=draft.current_revision_id,
        )
    assert await _digests(bundle_storage) == before_objects
    assert await _revision_count(session, draft.draft_id) == 1


@pytest.mark.parametrize("path", [".gitignore", "environment/Dockerfile"])
async def test_tree_visible_context_files_are_readable_but_not_editable(
    session, users, bundle_storage, tmp_path: Path, path: str
) -> None:
    root = write_bundle(tmp_path / "bundle")
    (root / ".gitignore").write_text("*.scratch\n")
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    assert (
        await read_draft_file(session, bundle_storage, OWNER, draft.draft_id, path)
    ).path == path
    with pytest.raises(AuthoringValidationError):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            path,
            "not allowed\n",
            expected_revision=draft.current_revision_id,
        )


async def test_write_refuses_a_path_ignored_by_the_bundle_gitignore(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    (root / ".gitignore").write_text("solution/scratch.txt\n")
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    with pytest.raises(AuthoringValidationError, match="ignored"):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "solution/scratch.txt",
            "scratch\n",
            expected_revision=draft.current_revision_id,
        )


async def test_read_and_write_enforce_utf8_and_two_mib(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    (root / "solution" / "binary.txt").write_bytes(b"\xff")
    (root / "solution" / "large.txt").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    for path in ("solution/binary.txt", "solution/large.txt"):
        with pytest.raises(AuthoringValidationError):
            await read_draft_file(session, bundle_storage, OWNER, draft.draft_id, path)

    assert MAX_FILE_BYTES == 2 * 1024 * 1024
    accepted = "x" * MAX_FILE_BYTES
    written = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "solution/exact-limit.txt",
        accepted,
        expected_revision=draft.current_revision_id,
    )
    assert (
        await read_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "solution/exact-limit.txt",
        )
    ).content == accepted

    with pytest.raises(AuthoringValidationError, match="2 MiB"):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "solution/too-large.txt",
            accepted + "x",
            expected_revision=written.current_revision_id,
        )


async def test_expected_revision_is_a_compare_and_swap_and_conflicts_are_stable(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    advanced = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "instruction.md",
        "first writer\n",
        expected_revision=draft.current_revision_id,
    )

    with pytest.raises(AuthoringConflict) as caught:
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "instruction.md",
            "stale writer\n",
            expected_revision=draft.current_revision_id,
        )

    assert caught.value.status_code == 409
    assert caught.value.current_revision_id == advanced.current_revision_id
    assert await _revision_count(session, draft.draft_id) == 2
    assert (
        await read_draft_file(
            session, bundle_storage, OWNER, draft.draft_id, "instruction.md"
        )
    ).content == "first writer\n"


async def test_two_sessions_serialize_on_the_draft_row_and_one_writer_conflicts(
    database_url: str, bundle_storage, tmp_path: Path
) -> None:
    """The loser blocks on PostgreSQL, then observes the winner's revision.

    A disposable database is intentional.  The append-only revisions and their
    cyclic current-pointer FK make committed draft history undeletable by
    design, while two physical transactions can only race over committed rows.
    """
    from alembic import command
    from alembic.config import Config

    database_name = f"ge_test_authoring_race_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    created_database = False

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    user_id = f"authoring-race-{uuid4().hex}"
    principal = Principal(user_id=user_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    loser_task = None
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)

        async with factory() as setup:
            setup.add(
                User(user_id=user_id, role=Role.CONTRIBUTOR, display_name="Race Author")
            )
            await setup.flush()
            task = (
                await ingest_bundle(
                    setup,
                    bundle_storage,
                    principal,
                    write_bundle(tmp_path / "race-bundle", name=f"race/{uuid4().hex}"),
                    layered=True,
                )
            ).task
            initial = await create_or_resume_draft(
                setup, bundle_storage, principal, task.task_id
            )
            task_id = task.task_id
            draft_id = initial.draft_id
            await setup.commit()

        async with factory() as winner, factory() as loser, factory() as observer:
            await lock_task_identity(winner, task.org, task.name)
            await winner.execute(
                sa.select(Task).where(Task.task_id == task_id).with_for_update()
            )
            await winner.execute(
                sa.select(TaskDraft)
                .where(TaskDraft.draft_id == draft_id)
                .with_for_update()
            )
            loser_pid = await loser.scalar(sa.text("SELECT pg_backend_pid()"))
            loser_task = asyncio.create_task(
                write_draft_file(
                    loser,
                    bundle_storage,
                    principal,
                    draft_id,
                    "instruction.md",
                    "loser\n",
                    expected_revision=initial.current_revision_id,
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
            assert wait_event == "Lock", "second writer never blocked on the row"

            winner_result = await write_draft_file(
                winner,
                bundle_storage,
                principal,
                draft_id,
                "instruction.md",
                "winner\n",
                expected_revision=initial.current_revision_id,
            )
            await winner.commit()
            objects_after_winner = await _digests(bundle_storage)

            with pytest.raises(AuthoringConflict) as caught:
                await loser_task
            await loser.rollback()

            assert caught.value.current_revision_id == winner_result.current_revision_id
            assert await _digests(bundle_storage) == objects_after_winner
            revision_count = await observer.scalar(
                sa.select(sa.func.count())
                .select_from(DraftRevision)
                .where(DraftRevision.draft_id == draft_id)
            )
            assert revision_count == 2
    finally:
        if loser_task is not None and not loser_task.done():
            loser_task.cancel()
            with suppress(asyncio.CancelledError):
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


async def test_share_revocation_serializes_before_a_collaborator_write(
    database_url: str, bundle_storage, tmp_path: Path
) -> None:
    """A committed revocation wins before a waiting write can append history."""
    from alembic import command
    from alembic.config import Config

    database_name = f"ge_authoring_revoke_{uuid4().hex}"
    source_url = sa.engine.make_url(database_url)
    admin_url = source_url.set(database="postgres")
    race_url = source_url.set(database=database_name)
    admin_engine = create_async_engine(
        admin_url, isolation_level="AUTOCOMMIT", poolclass=sa.pool.NullPool
    )
    race_engine = create_async_engine(race_url, poolclass=sa.pool.NullPool)
    created_database = False

    def migrate() -> None:
        config = Config(str(API_ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(API_ROOT / "migrations"))
        sync_url = race_url.render_as_string(hide_password=False).replace(
            "+asyncpg", "+psycopg"
        )
        config.cmd_opts = Namespace(x=[f"url={sync_url}"])
        command.upgrade(config, "head")

    owner_id = f"authoring-owner-{uuid4().hex}"
    editor_id = f"authoring-editor-{uuid4().hex}"
    owner = Principal(user_id=owner_id, role=Role.CONTRIBUTOR)
    editor = Principal(user_id=editor_id, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(race_engine, expire_on_commit=False)
    writer_task = None
    try:
        async with admin_engine.connect() as admin:
            await admin.exec_driver_sql(f'CREATE DATABASE "{database_name}"')
        created_database = True
        await asyncio.to_thread(migrate)

        async with factory() as setup:
            setup.add_all(
                [
                    User(user_id=owner_id, role=Role.CONTRIBUTOR, display_name="Owner"),
                    User(
                        user_id=editor_id,
                        role=Role.CONTRIBUTOR,
                        display_name="Editor",
                    ),
                ]
            )
            await setup.flush()
            task = (
                await ingest_bundle(
                    setup,
                    bundle_storage,
                    owner,
                    write_bundle(
                        tmp_path / "revoke-race-bundle",
                        name=f"revoke/{uuid4().hex}",
                    ),
                    layered=True,
                )
            ).task
            task.visibility = TaskVisibility.COLLABORATIVE
            setup.add(
                TaskShare(
                    task_id=task.task_id,
                    user_id=editor_id,
                    can_edit=True,
                    granted_by=owner_id,
                )
            )
            initial = await create_or_resume_draft(
                setup, bundle_storage, owner, task.task_id
            )
            task_id = task.task_id
            draft_id = initial.draft_id
            revision_id = initial.current_revision_id
            await setup.commit()

        async with factory() as revoker, factory() as writer, factory() as observer:
            task = await revoker.get(Task, task_id)
            assert task is not None
            assert await revoke_share(revoker, task, owner, editor_id)

            writer_pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))
            writer_task = asyncio.create_task(
                write_draft_file(
                    writer,
                    bundle_storage,
                    editor,
                    draft_id,
                    "instruction.md",
                    "must not land after revocation\n",
                    expected_revision=revision_id,
                )
            )

            wait_event = None
            for _ in range(100):
                wait_event = await observer.scalar(
                    sa.text(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"
                    ).bindparams(pid=writer_pid)
                )
                if wait_event == "Lock":
                    break
                if writer_task.done():
                    break
                await asyncio.sleep(0.01)
            assert wait_event == "Lock", "collaborator write did not wait on revocation"

            await revoker.commit()
            with pytest.raises(AuthoringNotFound):
                await writer_task
            await writer.rollback()
            assert (
                await observer.scalar(
                    sa.select(sa.func.count())
                    .select_from(DraftRevision)
                    .where(DraftRevision.draft_id == draft_id)
                )
                == 1
            )
    finally:
        if writer_task is not None and not writer_task.done():
            writer_task.cancel()
            with suppress(asyncio.CancelledError):
                await writer_task
        await race_engine.dispose()
        if created_database:
            async with admin_engine.connect() as admin:
                await admin.exec_driver_sql(f'DROP DATABASE "{database_name}"')
        await admin_engine.dispose()


async def test_identical_write_is_a_true_no_op(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    before_objects = await _digests(bundle_storage)
    original = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "instruction.md"
    )

    result = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        original.path,
        original.content,
        expected_revision=draft.current_revision_id,
    )

    assert result.current_revision_id == draft.current_revision_id
    assert await _revision_count(session, draft.draft_id) == 1
    assert await _digests(bundle_storage) == before_objects


async def test_task_toml_may_change_without_rewriting_unrelated_harbor_semantics(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    replacement = """version = "1.0"

[task]
name = "acme/widget"
description = "edited without a TOML round trip"

[verifier]
environment_mode = "separate"

[verifier.environment]
docker_image = "grader:latest"

[environment]
cpus = 2
network = false

[[environment.mcp_servers]]
name = "sheets"
transport = "stdio"
command = "sheets-mcp"
"""

    written = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "task.toml",
        replacement,
        expected_revision=draft.current_revision_id,
    )

    landed = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "task.toml"
    )
    assert landed.content == replacement
    assert landed.revision_id == written.current_revision_id


async def test_task_toml_cannot_change_the_drafts_identity(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    original = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "task.toml"
    )

    with pytest.raises(AuthoringValidationError, match="identity"):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "task.toml",
            original.content.replace("acme/widget", "other/name", 1),
            expected_revision=draft.current_revision_id,
        )

    assert await _revision_count(session, draft.draft_id) == 1


async def test_a_deep_task_toml_is_refused_before_authoring_parses_it(
    session, users, bundle_storage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload bound on task.toml nesting runs before the identity parse, so a
    small file of thousands of dotted keys never reaches tomllib."""
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    original = await read_draft_file(
        session, bundle_storage, OWNER, draft.draft_id, "task.toml"
    )
    parses: list[str] = []
    monkeypatch.setattr(
        "ge_api.services.authoring.tomllib.loads", lambda text: parses.append(text)
    )

    with pytest.raises(AuthoringValidationError, match="nests past 64 levels"):
        await write_draft_file(
            session,
            bundle_storage,
            OWNER,
            draft.draft_id,
            "task.toml",
            original.content + "a" + ".a" * 4000 + ' = "x"\n',
            expected_revision=draft.current_revision_id,
        )

    assert parses == []
    assert await _revision_count(session, draft.draft_id) == 1


async def test_rewardkit_editor_accepts_only_its_unambiguous_application_subset(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """This is our editor policy, not a claim about RewardKit validity."""
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    draft = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)

    aggregator = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/reward.toml",
        "[reward]\nversion = 1\n",
        expected_revision=draft.current_revision_id,
    )
    rubric = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/accuracy/rubric.toml",
        "[rubric]\nname = 'accuracy'\n",
        expected_revision=aggregator.current_revision_id,
    )
    second_dimension = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        draft.draft_id,
        "tests/style/rubric.toml",
        "[rubric]\nname = 'style'\n",
        expected_revision=rubric.current_revision_id,
    )

    for path in (
        "tests/judge.toml",
        "tests/.hidden/rubric.toml",
        "tests/accuracy/extra.toml",
    ):
        with pytest.raises(AuthoringValidationError, match="authoring policy"):
            await write_draft_file(
                session,
                bundle_storage,
                OWNER,
                draft.draft_id,
                path,
                "[rubric]\nname = 'ambiguous'\n",
                expected_revision=second_dimension.current_revision_id,
            )


async def test_revert_appends_a_revision_restoring_both_content_digests(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    root = write_bundle(tmp_path / "bundle")
    original_instruction = (root / "instruction.md").read_text()
    task = (
        await ingest_bundle(session, bundle_storage, OWNER, root, layered=True)
    ).task
    initial = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    changed = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        "instruction.md",
        "changed\n",
        expected_revision=initial.current_revision_id,
    )
    changed_again = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        "solution/note.md",
        "new readme\n",
        expected_revision=changed.current_revision_id,
    )

    reverted = await revert_draft(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        initial.current_revision_id,
        expected_revision=changed_again.current_revision_id,
    )

    assert reverted.current_revision_id not in {
        initial.current_revision_id,
        changed.current_revision_id,
        changed_again.current_revision_id,
    }
    assert reverted.manifest_digest == initial.manifest_digest
    assert reverted.harbor_digest == initial.harbor_digest
    assert await _revision_count(session, initial.draft_id) == 4
    assert (
        await read_draft_file(
            session,
            bundle_storage,
            OWNER,
            initial.draft_id,
            "instruction.md",
        )
    ).content == original_instruction


async def test_old_manifests_remain_immutable_and_each_harbor_digest_is_real(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    initial = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    changed = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        "instruction.md",
        "changed\n",
        expected_revision=initial.current_revision_id,
    )

    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    await bundle_storage.materialise_dir(initial.manifest_digest, old_dir)
    await bundle_storage.materialise_dir(changed.manifest_digest, new_dir)

    assert (old_dir / "instruction.md").read_text() != "changed\n"
    assert (new_dir / "instruction.md").read_text() == "changed\n"
    assert harbor_content_digest(old_dir) == initial.harbor_digest
    assert harbor_content_digest(new_dir) == changed.harbor_digest


async def test_authoring_never_mints_or_mutates_task_rows(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    before = (
        task.task_id,
        task.digest,
        task.archive_digest,
        task.version,
        task.superseded_by_task_id,
    )
    initial = await create_or_resume_draft(session, bundle_storage, OWNER, task.task_id)
    changed = await write_draft_file(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        "instruction.md",
        "changed\n",
        expected_revision=initial.current_revision_id,
    )
    await revert_draft(
        session,
        bundle_storage,
        OWNER,
        initial.draft_id,
        initial.current_revision_id,
        expected_revision=changed.current_revision_id,
    )

    await session.refresh(task)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 1
    assert (
        task.task_id,
        task.digest,
        task.archive_digest,
        task.version,
        task.superseded_by_task_id,
    ) == before


class _TarOnlyStorage:
    """A configured legacy backend with no layered authoring capabilities."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def get_bytes(self, digest: str) -> bytes:
        self.calls.append(f"get:{digest}")
        return b""

    async def put_bytes(self, data: bytes, *, content_type: str | None = None):
        del data, content_type
        self.calls.append("put")
        raise AssertionError("capability check happened after a write")


async def test_unsupported_storage_fails_before_any_database_or_cas_mutation(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    task = await _seed_task(session, bundle_storage, tmp_path / "bundle")
    storage = _TarOnlyStorage()
    before_tasks = await session.scalar(sa.select(sa.func.count()).select_from(Task))

    with pytest.raises(AuthoringStorageUnavailable) as caught:
        await create_or_resume_draft(session, cast(Any, storage), OWNER, task.task_id)

    assert caught.value.code == "layered_authoring_unavailable"
    assert storage.calls == []
    assert await session.scalar(sa.select(sa.func.count()).select_from(TaskDraft)) == 0
    revision_count = await session.scalar(
        sa.select(sa.func.count()).select_from(DraftRevision)
    )
    task_count = await session.scalar(sa.select(sa.func.count()).select_from(Task))
    assert revision_count == 0
    assert task_count == before_tasks


def test_a_storage_satisfying_the_port_is_accepted_for_authoring() -> None:
    """Review (layer 5): `get_bytes` left the storage port, so a store without it
    is still layered authoring storage."""
    from ge_api.services.authoring import _require_layered_storage

    class PortOnly:
        """The layered port's authoring methods, and no `get_bytes`."""

        async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
            """Unused."""
            raise AssertionError

        async def put_bytes(self, data: bytes, *, content_type: str | None = None):
            """Unused."""
            raise AssertionError

        async def put_dir_layered(self, root: Path):
            """Unused."""
            raise AssertionError

        async def materialise_dir(self, digest: str, target: Path) -> None:
            """Unused."""
            raise AssertionError

    storage = PortOnly()
    assert _require_layered_storage(storage) is storage
