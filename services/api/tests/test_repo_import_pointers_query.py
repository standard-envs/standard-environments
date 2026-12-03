"""Mocked SQL-shape, prefetch, and cap tests for `repo_import_pointers` (STA-79)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from repo_import_pointer_support import (
    OWNER,
    STRANGER,
    FakeGithub,
    FakeSession,
    SpyStorage,
    TaskRow,
    compile_pg,
    git_blob_sha,
    pointer_toml,
    stage_manifest,
    task_files,
    tree_entry,
)

from ge_api.db.base import text_array
from ge_api.db.tables import Task
from ge_api.services import repo_import_pointers, repo_imports
from ge_api.services.repo_imports import TaskImportRefused, _scan_pointed, read_folder
from ge_api.services.visibility import visible_to
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import StoredObject


@pytest.mark.asyncio
async def test_prefetch_scan_pointed_skips_unowned_manifest_without_reading_storage(
    tmp_path: Path,
) -> None:
    """`_scan_pointed` enforces ownership and reads each kept pointer only once."""
    storage = SpyStorage(tmp_path / "cas")
    stranger_manifest, _ = await stage_manifest(
        storage, {"secret.txt": b"stranger secret\n"}
    )
    pointer_raw = pointer_toml(stranger_manifest)
    stored_pointer = await storage.put_bytes(pointer_raw)
    pointer_entry = tree_entry("inputs.cas.toml", pointer_raw)
    session = FakeSession(
        import_id=uuid4(),
        source_id=uuid4(),
        tasks=[
            TaskRow(
                contributor_id=STRANGER,
                digest="sha256:" + "5" * 64,
                archive_digest=stranger_manifest,
                visibility=TaskVisibility.PRIVATE,
            )
        ],
    )

    await _scan_pointed(
        session,  # type: ignore[arg-type]
        storage,
        OWNER,
        {
            "evals/demo-a": (pointer_entry,),
            "evals/demo-b": (pointer_entry,),
        },
        {pointer_entry.sha: stored_pointer},
        "ge-sk-",
    )

    assert stranger_manifest not in storage.prefix_reads
    assert len(session.compiled_queries) == 1
    assert len(session.scalar_queries) == 1
    # Each folder reads its kept pointer once in `parse_kept_pointers`, never again
    # during `expand_pointers`.
    assert storage.prefix_reads.count(stored_pointer.digest) == 2


def test_allowed_pointer_manifests_sql_covers_visible_drafts_and_fork_parents() -> None:
    """The ownership SQL unites visible tasks, benchmark grants, drafts, and forks."""
    digest = "sha256:" + "a" * 64
    stmt = repo_import_pointers.allowed_pointer_manifests_query(
        OWNER, Role.CONTRIBUTOR, {digest}
    )
    assert len(stmt.selects) == 4
    expected_visible = sa.select(Task.archive_digest).where(
        Task.archive_digest == sa.any_(text_array([digest])),
        visible_to(Principal(user_id=OWNER, role=Role.CONTRIBUTOR)),
    )
    actual_visible_sql, actual_visible_params = compile_pg(stmt.selects[0])
    expected_visible_sql, expected_visible_params = compile_pg(expected_visible)
    assert actual_visible_sql == expected_visible_sql
    assert actual_visible_params == expected_visible_params
    sql, params = compile_pg(stmt)
    lowered = sql.lower()
    assert " or true" not in lowered
    assert "= any (" in lowered
    assert "from task_shares" in lowered
    assert "from custom_benchmark_tasks join custom_benchmarks" in lowered
    assert "from custom_benchmark_shares" in lowered
    assert "from draft_revisions join task_drafts" in lowered
    assert "forked_from_digest = tasks.digest" in lowered
    assert "task_drafts.forked_from_digest = tasks.digest" in lowered
    assert OWNER in params.values()
    assert TaskVisibility.BENCHMARK in params.values()
    assert TaskVisibility.LISTED in params.values()
    assert ReviewState.ACCEPTED in params.values()


def test_allowed_pointer_manifests_query_binds_large_digest_set_as_array() -> None:
    """9,000 distinct digests bind via `ANY` without asyncpg parameter overflow."""
    digests = {f"sha256:{i:064x}" for i in range(9_000)}
    stmt = repo_import_pointers.allowed_pointer_manifests_query(
        OWNER, Role.CONTRIBUTOR, digests
    )
    sql, params = compile_pg(stmt)
    assert "= any (" in sql.lower()
    assert len(params) < 20


@pytest.mark.asyncio
async def test_oversized_streamed_pointer_uses_max_manifest_bytes_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streamed pointer exceeding `MAX_MANIFEST_BYTES` fails before `_copy_blobs`."""
    storage = SpyStorage(tmp_path / "cas")
    oversized = b"x" * (repo_imports.MAX_MANIFEST_BYTES + 1)
    files = task_files(tmp_path, {"inputs.cas.toml": b'manifest = "sha256:0"\n'})
    github = FakeGithub(files)
    pointer_sha = git_blob_sha(files["inputs.cas.toml"])
    github._by_sha[pointer_sha] = oversized
    session = FakeSession(import_id=uuid4(), source_id=uuid4())
    copy_called = False

    async def spy_copy(*args: Any, **kwargs: Any) -> dict[str, StoredObject]:
        """Record any `_copy_blobs` call before refusal."""
        nonlocal copy_called
        copy_called = True
        return {}

    monkeypatch.setattr(repo_imports, "_copy_blobs", spy_copy)

    with pytest.raises(
        TaskImportRefused,
        match=re.escape(
            f"inputs.cas.toml is over {repo_imports.MAX_MANIFEST_BYTES} bytes"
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


@pytest.mark.asyncio
async def test_pointerless_folder_skips_user_role_query(tmp_path: Path) -> None:
    """A folder with no `*.cas.toml` pointers never queries `users.role`."""
    storage = SpyStorage(tmp_path / "cas")
    session = FakeSession(import_id=uuid4(), source_id=uuid4())
    github = FakeGithub(task_files(tmp_path, {}))

    result = await read_folder(
        session,  # type: ignore[arg-type]
        storage,
        github,  # type: ignore[arg-type]
        session.import_id,
        session.path,
    )

    assert result is not None
    assert not session.scalar_queries
