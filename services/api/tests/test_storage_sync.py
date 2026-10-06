"""Retiring the laptop's legacy CAS: every digest it holds, or every one a
row reaches, is copied into the configured store and verified by digest."""

from __future__ import annotations

import argparse
import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

import ge_api.cli as api_cli
from ge_api.db.tables import JobSubmission
from ge_api.services.content_store_sweep import configured_content_stores
from ge_api.services.storage_sync import sync_storage
from ge_api.settings import ApiSettings
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import Settings, StorageSettings
from ge_core.layer_manifest import decode_layer_manifest
from ge_core.ports.runner import RunStatus


async def _three(source: LocalFileStorage, target: LocalFileStorage) -> list[str]:
    digests = [(await source.put_bytes(f"blob-{n}".encode())).digest for n in range(3)]
    await target.put_bytes(b"blob-0")
    return digests


async def test_it_copies_what_the_target_lacks_and_counts_what_it_has(
    session, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digests = await _three(source, target)

    report = await sync_storage(session, source, target)

    assert (report.scanned, report.present) == (3, 1)
    assert sorted(report.copied) == sorted(digests[1:])
    for digest in digests:
        assert await target.exists(digest)


async def test_bytes_that_do_not_hash_to_their_name_are_corrupt_and_stay_behind(
    session, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digest = (await source.put_bytes(b"original")).digest
    Path((await source.url_for(digest)).removeprefix("file://")).write_bytes(b"rot")

    report = await sync_storage(session, source, target)

    assert report.corrupt == [digest]
    assert report.copied == []
    assert not await target.exists(digest)


async def test_referenced_only_skips_a_digest_no_row_names(
    session, users, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    named = (await source.put_bytes(b"retained output")).digest
    unnamed = (await source.put_bytes(b"nobody names me")).digest
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            source_evidence_digest=named,
        )
    )
    await session.flush()

    report = await sync_storage(session, source, target, referenced_only=True)

    assert named in report.copied
    assert unnamed not in report.copied
    assert not await target.exists(unnamed)


async def test_a_referenced_digest_neither_store_holds_is_lost(
    session, users, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    gone = "sha256:" + "e" * 64
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            source_evidence_digest=gone,
        )
    )
    await session.flush()

    report = await sync_storage(session, source, target, referenced_only=True)

    assert gone in report.lost


async def test_a_dry_run_copies_nothing_and_reports_the_same_counts(
    session, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digests = await _three(source, target)

    report = await sync_storage(session, source, target, dry_run=True)

    assert (report.scanned, report.present, len(report.copied)) == (3, 1, 2)
    assert not await target.exists(digests[1])


async def test_a_relative_root_is_resolved_rather_than_reported_corrupt(
    session, tmp_path: Path, monkeypatch, capsys
) -> None:
    """A relative root cannot become a file URI; every copy would read corrupt."""
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digest = (await source.put_bytes(b"blob")).digest

    @asynccontextmanager
    async def scope(settings=None):
        yield session

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(api_cli, "build_object_storage", lambda _settings: target)
    args = argparse.Namespace(
        from_root=Path("legacy"), referenced_only=False, dry_run=False
    )

    assert await api_cli._run_storage_sync(args) == 0
    assert "copied=1 corrupt=0" in capsys.readouterr().out
    assert await target.exists(digest)


async def test_a_referenced_digest_a_lane_bucket_holds_is_present_not_lost(
    session, users, tmp_path: Path
) -> None:
    """A gcpbatch tree lives in its lane's bucket, not the CAS."""
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    lane = LocalFileStorage(tmp_path / "lane")
    tree = (await lane.put_bytes(b"batch phase tree")).digest
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            source_evidence_digest=tree,
        )
    )
    await session.flush()

    report = await sync_storage(
        session, source, target, referenced_only=True, elsewhere=[lane]
    )

    assert tree not in report.lost
    assert not await target.exists(tree)


async def test_a_dry_run_reports_corrupt_bytes_a_real_sync_would_refuse(
    session, tmp_path: Path
) -> None:
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digest = (await source.put_bytes(b"original")).digest
    Path((await source.url_for(digest)).removeprefix("file://")).write_bytes(b"rot")

    report = await sync_storage(session, source, target, dry_run=True)

    assert (report.corrupt, report.copied) == ([digest], [])


async def test_a_truncated_target_object_is_mismatched_not_present(
    session, tmp_path: Path
) -> None:
    """A clean run retires the source, so a damaged target copy must not pass."""
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "bucket")
    digest = (await source.put_bytes(b"the whole object")).digest
    await target.put_bytes(b"the whole object")
    Path((await target.url_for(digest)).removeprefix("file://")).write_bytes(b"the")

    report = await sync_storage(session, source, target)

    assert (report.mismatched, report.present) == ([digest], 0)


@pytest.mark.parametrize(
    ("replica", "source_present", "expected_status"),
    [("protected", False, 1), ("protected", True, 0), ("lane", False, 0)],
)
async def test_cli_repairs_public_tree_without_counting_protected_copies(
    session,
    users,
    tmp_path,
    monkeypatch,
    capsys,
    replica,
    source_present,
    expected_status,
) -> None:
    """Private originals cannot satisfy a public manifest's missing leaf; lanes can."""
    source = LocalFileStorage(tmp_path / "legacy")
    target = LocalFileStorage(tmp_path / "default")
    protected = LocalFileStorage(tmp_path / "protected")
    lane = LocalFileStorage(tmp_path / "lane")
    tree = tmp_path / "trial-output"
    agent = tree / "review__trial" / "agent"
    agent.mkdir(parents=True)
    (agent / "trajectory.json").write_text(
        json.dumps(
            {
                "schema_version": "ATIF-v1.2",
                "agent": {"name": "codex"},
                "steps": [{"step_id": 1, "source": "agent", "message": "review"}],
            }
        )
    )
    root = await source.put_dir_layered(tree)
    manifest = await source.get_bytes(root.digest)
    leaf = next(
        entry.digest
        for entry in decode_layer_manifest(manifest)
        if entry.path == "review__trial/agent/trajectory.json"
    )
    assert leaf is not None
    await target.put_bytes(manifest)
    replica_store = protected if replica == "protected" else lane
    assert (await replica_store.put_dir_layered(tree)).digest == root.digest
    if not source_present:
        assert await source.delete(leaf)
    session.add(
        JobSubmission(
            job_id=uuid4(),
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            harbor_job_config={},
            source_evidence_digest=root.digest,
        )
    )
    await session.flush()
    settings = Settings(
        _env_file=None,
        storage=StorageSettings(backend="local", root=tmp_path / "default"),
    )
    api_settings = ApiSettings(
        _env_file=None,
        protected_evidence_storage=StorageSettings(
            backend="local", root=tmp_path / "protected"
        ),
    )

    @asynccontextmanager
    async def scope(settings=None):
        """Use the isolated test transaction for the actual CLI repair."""
        yield session

    async def stores(settings, default_storage):
        """Visit configured real private storage and a retained lane replica."""
        async for name, store in configured_content_stores(settings, default_storage):
            yield name, store
        yield "gcpbatch:retained-test-lane", lane

    monkeypatch.setattr(api_cli, "get_settings", lambda: settings)
    monkeypatch.setattr("ge_api.settings.get_api_settings", lambda: api_settings)
    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(api_cli, "configured_content_stores", stores)
    args = argparse.Namespace(
        from_root=tmp_path / "legacy", referenced_only=True, dry_run=False
    )

    assert await api_cli._run_storage_sync(args) == expected_status
    output = capsys.readouterr().out
    assert f"lost={int(expected_status != 0)}" in output
    assert f"copied={int(source_present)}" in output
    assert await target.exists(leaf) is source_present
    if expected_status:
        assert f"lost {leaf}" in output
    if source_present:
        assert await target.get_bytes(leaf) == await protected.get_bytes(leaf)
