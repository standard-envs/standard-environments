"""Mocked import tests for STA-79: owner, fork-parent, and visibility pointer checks."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from repo_import_pointer_support import (
    OWNER,
    STRANGER,
    DraftRevisionRow,
    DraftRow,
    FakeGithub,
    FakeSession,
    SpyStorage,
    TaskRow,
    pointer_toml,
    stage_manifest,
    task_files,
)

from ge_api.services import repo_imports
from ge_api.services.repo_imports import TaskImportRefused, read_folder
from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    read_layer_manifest,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.storage import StoredObject


@pytest.mark.asyncio
async def test_stranger_private_manifest_is_refused_before_copy_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stranger's private task manifest is refused before `_copy_blobs` runs."""
    storage = SpyStorage(tmp_path / "cas")
    secret_manifest, _ = await stage_manifest(
        storage, {"data/secret.txt": b"stranger secret payload\n"}
    )
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=[
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "1" * 64,
                archive_digest=secret_manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        ],
    )
    github = FakeGithub(
        task_files(tmp_path, {"inputs.cas.toml": pointer_toml(secret_manifest)})
    )
    copy_called = False
    original_copy = repo_imports._copy_blobs

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        """Record any `_copy_blobs` call and forward to the real helper."""
        nonlocal copy_called
        copy_called = True
        return await original_copy(*args, **kwargs)

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {secret_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session.import_id,
            session.path,
        )

    assert not copy_called
    assert secret_manifest not in storage.prefix_reads
    assert not storage.exists_checks


@pytest.mark.asyncio
async def test_self_staged_manifest_is_refused_before_copy_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed fake layer-manifest JSON file cannot be named by a pointer."""
    storage = SpyStorage(tmp_path / "cas")
    victim = await storage.put_bytes(b"victim private blob\n")
    fake_manifest_raw = encode_layer_manifest(
        [LayerEntry("leak.txt", victim.digest, victim.size_bytes, mode=0o644)]
    )
    fake_manifest_digest = f"sha256:{hashlib.sha256(fake_manifest_raw).hexdigest()}"
    session = FakeSession(import_id=uuid4(), source_id=uuid4())
    github = FakeGithub(
        task_files(
            tmp_path,
            {
                "staged.json": fake_manifest_raw,
                "inputs.cas.toml": pointer_toml(fake_manifest_digest),
            },
        )
    )
    copy_called = False
    original_copy = repo_imports._copy_blobs

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        """Record any `_copy_blobs` call and forward to the real helper."""
        nonlocal copy_called
        copy_called = True
        return await original_copy(*args, **kwargs)

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    # First attempt: self-staged manifest not yet in CAS.
    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {fake_manifest_digest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session.import_id,
            session.path,
        )
    assert not copy_called
    assert fake_manifest_digest not in storage.prefix_reads

    # Second attempt: even if prefetch already copied the fake manifest blob to CAS.
    await storage.put_bytes(fake_manifest_raw)
    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {fake_manifest_digest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session.import_id,
            session.path,
        )
    assert not copy_called
    assert fake_manifest_digest not in storage.prefix_reads


@pytest.mark.asyncio
async def test_existence_oracle_matches_missing_manifest_refusal(
    tmp_path: Path,
) -> None:
    """An unowned existing manifest and a missing digest give the exact same refusal."""
    storage = SpyStorage(tmp_path / "cas")
    stranger_manifest, _ = await stage_manifest(
        storage, {"archive.tar.gz": b"not-a-real-tar"}
    )
    missing_digest = "sha256:" + "f" * 64
    tasks = [
        TaskRow(
            contributor_id=STRANGER,
            digest="sha256:" + "2" * 64,
            archive_digest=stranger_manifest,
            visibility=TaskVisibility.PRIVATE,
        )
    ]

    async def run_for(digest: str) -> str:
        """Run `read_folder` for a pointer naming *digest* and return the refusal."""
        session = FakeSession(import_id=uuid4(), source_id=uuid4(), tasks=tasks)
        github = FakeGithub(
            task_files(tmp_path, {"inputs.cas.toml": pointer_toml(digest)})
        )
        with pytest.raises(TaskImportRefused) as exc_info:
            await read_folder(
                session,  # type: ignore[arg-type]
                storage,
                github,  # type: ignore[arg-type]
                session.import_id,
                session.path,
            )
        return str(exc_info.value)

    stranger_error = await run_for(stranger_manifest)
    missing_error = await run_for(missing_digest)

    assert (
        stranger_error
        == f"inputs.cas.toml: {stranger_manifest} is not in the content store"
    )
    assert (
        missing_error
        == f"inputs.cas.toml: {missing_digest} is not in the content store"
    )
    assert stranger_error.replace(stranger_manifest, "<D>") == missing_error.replace(
        missing_digest, "<D>"
    )
    assert stranger_manifest not in storage.prefix_reads
    assert missing_digest not in storage.prefix_reads
    assert not storage.exists_checks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "own_task",
        "own_draft",
        "own_fork",
        "fork_parent_from_task",
        "fork_parent_from_draft",
        "public_benchmark_task",
        "public_listed_accepted_task",
        "shared_task_with_grant",
        "public_custom_benchmark_member",
        "shared_custom_benchmark_member",
    ],
)
async def test_allowed_manifests_import(tmp_path: Path, case: str) -> None:
    """Own, draft, fork, fork-parent, public, shared, and benchmark manifests import."""
    storage = SpyStorage(tmp_path / "cas")
    manifest, _ = await stage_manifest(storage, {"payload.txt": b"hello world\n"})
    parent_digest = "sha256:" + "a" * 64
    tasks: list[TaskRow] = []
    drafts: list[DraftRow] = []
    revisions: list[DraftRevisionRow] = []

    if case == "own_task":
        tasks.append(
            TaskRow(
                contributor_id=OWNER,
                digest="sha256:" + "b" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        )
    elif case == "own_draft":
        draft_id = uuid4()
        drafts.append(DraftRow(draft_id=draft_id, contributor_id=OWNER))
        revisions.append(DraftRevisionRow(draft_id=draft_id, manifest_digest=manifest))
    elif case == "own_fork":
        tasks.append(
            TaskRow(
                contributor_id=OWNER,
                digest="sha256:" + "c" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
                forked_from_digest=parent_digest,
            )
        )
    elif case == "fork_parent_from_task":
        tasks.extend(
            [
                TaskRow(
                    contributor_id=STRANGER,
                    digest=parent_digest,
                    archive_digest=manifest,
                    visibility=TaskVisibility.PRIVATE,
                ),
                TaskRow(
                    contributor_id=OWNER,
                    digest="sha256:" + "d" * 64,
                    archive_digest="sha256:" + "e" * 64,
                    visibility=TaskVisibility.PRIVATE,
                    forked_from_digest=parent_digest,
                ),
            ]
        )
    elif case == "fork_parent_from_draft":
        draft_id = uuid4()
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest=parent_digest,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        )
        drafts.append(
            DraftRow(
                draft_id=draft_id,
                contributor_id=OWNER,
                forked_from_digest=parent_digest,
            )
        )
    elif case == "public_benchmark_task":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "3" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.BENCHMARK,
            )
        )
    elif case == "public_listed_accepted_task":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "4" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.LISTED,
                state=ReviewState.ACCEPTED,
            )
        )
    elif case == "shared_task_with_grant":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "5" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.SHARED,
                shared_with=frozenset({OWNER}),
            )
        )
    elif case == "public_custom_benchmark_member":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "6" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
                in_public_benchmark=True,
            )
        )
    elif case == "shared_custom_benchmark_member":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "7" * 64,
                archive_digest=manifest,
                visibility=TaskVisibility.PRIVATE,
                shared_benchmark_users=frozenset({OWNER}),
            )
        )

    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=tasks,
        drafts=drafts,
        revisions=revisions,
    )
    github = FakeGithub(
        task_files(tmp_path, {"inputs.cas.toml": pointer_toml(manifest)})
    )

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        github,  # type: ignore[arg-type]
        session.import_id,
        session.path,
    )

    assert result is not None
    _, read = result
    assert read.prepared.stored.digest.startswith("sha256:")
    assert manifest in storage.prefix_reads
    bundle_entries = {
        entry.path: entry.digest
        for entry in decode_layer_manifest(
            await read_layer_manifest(storage, read.prepared.stored.digest)
        )
    }
    assert bundle_entries["inputs/payload.txt"] == digest_bytes(b"hello world\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_admin_owned_source_imports_unindexed_staged_manifest(
    tmp_path: Path, role: Role
) -> None:
    """An admin-owned source may point at an unindexed raw-staged manifest."""
    storage = SpyStorage(tmp_path / "cas")
    staged_manifest, _ = await stage_manifest(
        storage, {"snapshot/catalog.sqlite": b"eval snapshot\n"}
    )
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        owner_role=role,
    )
    github = FakeGithub(
        task_files(tmp_path, {"snapshot.cas.toml": pointer_toml(staged_manifest)})
    )

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        github,  # type: ignore[arg-type]
        session.import_id,
        session.path,
    )

    assert result is not None
    _, read = result
    assert staged_manifest in storage.prefix_reads
    bundle_entries = {
        entry.path: entry.digest
        for entry in decode_layer_manifest(
            await read_layer_manifest(storage, read.prepared.stored.digest)
        )
    }
    assert bundle_entries["snapshot/snapshot/catalog.sqlite"] == digest_bytes(
        b"eval snapshot\n"
    )


@pytest.mark.asyncio
async def test_contributor_owned_source_refuses_unindexed_staged_manifest(
    tmp_path: Path,
) -> None:
    """A contributor-owned source pointing at an unindexed manifest is refused."""
    storage = SpyStorage(tmp_path / "cas")
    staged_manifest, _ = await stage_manifest(
        storage, {"snapshot/catalog.sqlite": b"eval snapshot\n"}
    )
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        owner_role=Role.CONTRIBUTOR,
    )
    github = FakeGithub(
        task_files(tmp_path, {"snapshot.cas.toml": pointer_toml(staged_manifest)})
    )

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"snapshot.cas.toml: {staged_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session.import_id,
            session.path,
        )

    assert staged_manifest not in storage.prefix_reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "stranger_draft",
        "unaccepted_listed_task",
        "unforked_sibling_version",
        "unshared_shared_task",
    ],
)
async def test_other_unowned_private_manifests_are_refused(
    tmp_path: Path, case: str
) -> None:
    """Stranger drafts, unaccepted listed tasks, and unforked siblings are refused."""
    storage = SpyStorage(tmp_path / "cas")
    target_manifest, _ = await stage_manifest(storage, {"secret.txt": b"private\n"})
    tasks: list[TaskRow] = []
    drafts: list[DraftRow] = []
    revisions: list[DraftRevisionRow] = []

    if case == "stranger_draft":
        draft_id = uuid4()
        drafts.append(DraftRow(draft_id=draft_id, contributor_id=STRANGER))
        revisions.append(
            DraftRevisionRow(draft_id=draft_id, manifest_digest=target_manifest)
        )
    elif case == "unaccepted_listed_task":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "6" * 64,
                archive_digest=target_manifest,
                visibility=TaskVisibility.LISTED,
                state=ReviewState.DRAFT,
            )
        )
    elif case == "unforked_sibling_version":
        v1_digest = "sha256:" + "7" * 64
        tasks.extend(
            [
                TaskRow(
                    contributor_id=STRANGER,
                    digest=v1_digest,
                    archive_digest="sha256:" + "8" * 64,
                    visibility=TaskVisibility.PRIVATE,
                ),
                TaskRow(
                    contributor_id=STRANGER,
                    digest="sha256:" + "9" * 64,
                    archive_digest=target_manifest,
                    visibility=TaskVisibility.PRIVATE,
                ),
                TaskRow(
                    contributor_id=OWNER,
                    digest="sha256:" + "0" * 64,
                    archive_digest="sha256:" + "1" * 64,
                    visibility=TaskVisibility.PRIVATE,
                    forked_from_digest=v1_digest,
                ),
            ]
        )
    elif case == "unshared_shared_task":
        tasks.append(
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "a" * 64,
                archive_digest=target_manifest,
                visibility=TaskVisibility.SHARED,
                shared_with=frozenset({"someone-else"}),
            )
        )

    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=tasks,
        drafts=drafts,
        revisions=revisions,
    )
    github = FakeGithub(
        task_files(tmp_path, {"inputs.cas.toml": pointer_toml(target_manifest)})
    )

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml: {target_manifest} is not in the content store"
        ),
    ):
        await read_folder(
            session,  # type: ignore[arg-type]
            storage,
            github,  # type: ignore[arg-type]
            session.import_id,
            session.path,
        )

    assert target_manifest not in storage.prefix_reads
