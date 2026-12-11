"""459: a purged run's content-store tree is reclaimed, never a live one's."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ge_api import cli  # collection pays this import, not one test's call
from ge_api.services.content_store_sweep import (
    SweepRefused,
    expand_manifest_leaves,
    reachable_digests,
    sweep_content_store,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

RUNNER = "dev-contributor"


def _handle(job_id, *, agent: str | None = None, grader: str | None = None) -> str:
    """Serialized as the gcpbatch runner writes it (`typed.model_dump_json()`)."""
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        agent=PhaseRecord(output_digest=agent),
        grader=PhaseRecord(output_digest=grader) if grader else None,
    ).model_dump_json()


def _tree(root: Path, *files: tuple[str, bytes]) -> Path:
    for name, payload in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root


async def test_the_sweep_never_walks_the_batch_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#710: the batch bucket's `sha256/` copy is gone and nothing writes trees there,
    so a GCP Batch estate adds no store; the sweep walks only the default CAS."""
    from unittest.mock import Mock

    from ge_api.services.content_store_sweep import configured_content_stores
    from ge_core.config import Settings, StorageSettings

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))
    settings = Settings(
        storage=StorageSettings(http_pool_size=1000),
        gcpbatch={
            "project": "project",
            "bucket": "project-batch",
            "worker_service_account": "ge-batch-worker@project.iam.gserviceaccount.com",
        },
    )

    names = [name async for name, _ in configured_content_stores(settings, Mock())]

    assert names == ["default"]
    client.bucket.assert_not_called()


async def test_destructive_sweep_requires_stopped_writer_confirmation() -> None:
    """Even an idle database cannot prove that uploads have stopped across stacks."""
    from unittest.mock import Mock

    session, storage = Mock(), Mock()
    with pytest.raises(SweepRefused, match="writers"):
        await sweep_content_store(session, storage, delete=True)
    assert not session.mock_calls and not storage.mock_calls


@pytest.mark.parametrize(("active_runs", "queued_analyses"), [(1, 0), (0, 1)])
async def test_destructive_sweep_refuses_active_runs_and_queued_analyses(
    active_runs: int, queued_analyses: int
) -> None:
    """Active-run and queued-analysis counts stop deletion after writer confirmation."""
    from unittest.mock import AsyncMock, Mock

    from sqlalchemy.dialects import postgresql

    session = Mock()
    session.scalar = AsyncMock(side_effect=[active_runs, queued_analyses])
    storage = Mock()

    with pytest.raises(SweepRefused, match="not terminal"):
        await sweep_content_store(session, storage, delete=True, writers_stopped=True)

    run_sql, analysis_sql = [
        call.args[0]
        .compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
        .string
        for call in session.scalar.await_args_list
    ]
    terminal = re.search(r"job_submissions\.status NOT IN \(([^)]+)\)", run_sql)
    assert terminal is not None
    assert {value.strip() for value in terminal[1].split(",")} == {
        "'succeeded'",
        "'failed'",
        "'cancelled'",
    }
    assert "WHERE analyses.status = 'queued'" in analysis_sql
    assert session.scalar.await_count == 2
    storage.iter_digests.assert_not_called()


class _Rows:
    """Small query-result stand-in for the session boundary."""

    def __init__(self, rows=()):
        """Hold the rows returned by one fake query."""
        self.rows = list(rows)

    def __iter__(self):
        """Iterate result rows as SQLAlchemy's buffered result does."""
        return iter(self.rows)

    def all(self):
        """Return all rows for a result consumed with `.all()`."""
        return self.rows

    def first(self):
        """Return the first row or `None` for an empty result."""
        return self.rows[0] if self.rows else None


class _MemoryStore:
    """In-memory object store that records one-object deletions."""

    def __init__(self, objects, manifests):
        """Initialize object sizes and encoded manifest bytes."""
        self.objects = dict(objects)
        self.manifests = dict(manifests)
        self.deleted = []

    async def iter_digests(self):
        """Yield the scan order captured when this listing begins."""
        for digest in tuple(self.objects):
            yield digest

    async def stat(self, digest):
        """Return the stored object's size."""
        return self.objects[digest]

    async def get_prefix(self, digest, limit):
        """Read a manifest prefix or report that no manifest is stored."""
        if digest not in self.manifests:
            raise FileNotFoundError(digest)
        return self.manifests[digest][:limit]

    async def delete(self, digest):
        """Delete one existing digest and record its order."""
        if digest not in self.objects:
            return False
        del self.objects[digest]
        self.deleted.append(digest)
        return True

    async def sweep_staging(self, *, older_than):
        """Report that this fake store has no staging objects."""
        return 0


def _purged_handle_session(job_id, external_ref):
    """Build a fake session for one purged, pre-ingest run."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.db.tables import JobSubmission

    async def scalars(statement):
        """Return the one purged job id and empty rows for other reads."""
        selected = list(statement.selected_columns)
        if (
            len(selected) == 1
            and selected[0].key == "job_id"
            and selected[0].table is JobSubmission.__table__
        ):
            return [job_id]
        return []

    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[0, 0, external_ref]),
        scalars=AsyncMock(side_effect=scalars),
        execute=AsyncMock(side_effect=[_Rows(), _Rows(), _Rows(), _Rows()]),
        flush=AsyncMock(),
    )
    return session


def _assert_purged_job_predicate(session):
    """Assert the fake's returned job ids come from the purged-job selection."""
    from sqlalchemy.dialects import postgresql

    from ge_api.db.tables import JobSubmission

    statement = next(
        call.args[0]
        for call in session.scalars.await_args_list
        if len(call.args[0].selected_columns) == 1
        and call.args[0].selected_columns[0].key == "job_id"
        and call.args[0].selected_columns[0].table is JobSubmission.__table__
    )
    sql = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    ).string
    assert "WHERE job_submissions.purged_at IS NOT NULL" in sql


def _purged_handle_store(root, leaf, unknown):
    """Create a manifest root, its leaf, and one unexplained object."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    manifest = encode_layer_manifest(
        [LayerEntry(path="output.txt", digest=leaf, size=3)]
    )
    return _MemoryStore({root: len(manifest), leaf: 3, unknown: 7}, {root: manifest})


async def test_truncated_destructive_sweep_keeps_purged_manifest_root() -> None:
    """A short listing cannot delete its root before all manifest leaves are scanned."""
    from uuid import uuid4

    root, leaf, unknown = ("sha256:" + value * 64 for value in "abc")
    job_id = uuid4()
    session = _purged_handle_session(job_id, _handle(job_id, agent=root))
    storage = _purged_handle_store(root, leaf, unknown)

    report = await sweep_content_store(
        session,
        storage,
        limit=1,
        delete=True,
        writers_stopped=True,
    )

    assert report.truncated
    assert report.deleted == []
    assert storage.deleted == []
    assert root in storage.objects and leaf in storage.objects
    _assert_purged_job_predicate(session)


async def test_delete_sweep_removes_purged_leaves_before_roots_and_keeps_unknowns() -> (
    None
):
    """A complete pass deletes traced leaves first and leaves unknown digests alone."""
    from uuid import uuid4

    root, leaf, unknown = ("sha256:" + value * 64 for value in "abc")
    job_id = uuid4()
    session = _purged_handle_session(job_id, _handle(job_id, agent=root))
    storage = _purged_handle_store(root, leaf, unknown)

    report = await sweep_content_store(
        session, storage, delete=True, writers_stopped=True
    )

    assert not report.truncated
    assert report.deleted == [leaf, root]
    assert report.from_purged_runs == 2
    assert report.unknown == 1
    assert storage.deleted == [leaf, root]
    assert unknown in storage.objects
    _assert_purged_job_predicate(session)


async def test_cli_refuses_delete_without_writer_confirmation(
    monkeypatch, capsys
) -> None:
    """The destructive CLI refuses before connecting to any configured store."""

    def unexpected_settings():
        """The refusal must happen before configuring a database or storage client."""
        raise AssertionError("connected before confirming maintenance")

    monkeypatch.setattr(cli, "get_settings", unexpected_settings)
    args = cli.build_parser().parse_args(["content-store-sweep", "--delete"])
    assert await cli._run_content_store_sweep(args) == 2
    assert "--writers-stopped" in capsys.readouterr().err


async def test_a_manifest_over_64_mib_still_names_its_files() -> None:
    """A skipped manifest's files read as unreferenced, which `--delete` removes."""
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    root, leaf = ("sha256:" + value * 64 for value in "ab")
    manifest = encode_layer_manifest(
        [LayerEntry(path="a" * (64 * 1024 * 1024), digest=leaf, size=3)]
    )
    storage = _MemoryStore({root: len(manifest)}, {root: manifest})

    assert await expand_manifest_leaves(storage, root) == {leaf}


async def test_an_archive_is_read_no_further_than_a_manifest_head() -> None:
    """With no size limit, the first bytes are what keep an archive out of memory."""
    from unittest.mock import AsyncMock

    root = "sha256:" + "a" * 64
    archive = b"\x1f\x8b" + b"x" * 100
    storage = _MemoryStore({root: len(archive)}, {root: archive})
    storage.get_prefix = AsyncMock(wraps=storage.get_prefix)

    assert await expand_manifest_leaves(storage, root) == frozenset()
    storage.get_prefix.assert_awaited_once_with(root, len(b'{"entries":['))


async def test_a_receipt_over_one_mib_still_keeps_what_it_names(monkeypatch) -> None:
    """A skipped receipt's snapshot reads as unreferenced, which `--delete` removes."""
    import json
    from unittest.mock import AsyncMock

    from ge_api.services import content_store_sweep

    receipt_digest, snapshot = ("sha256:" + value * 64 for value in "ab")
    receipt = json.dumps(
        {
            "project_input": {"snapshot_digest": snapshot},
            "padding": "x" * (1024 * 1024),
        }
    ).encode()
    storage = _MemoryStore({receipt_digest: len(receipt)}, {receipt_digest: receipt})
    for name in ("live_root_digests", "_skill2env_evidence_digests"):
        monkeypatch.setattr(
            content_store_sweep, name, AsyncMock(return_value={receipt_digest})
        )

    assert snapshot in await reachable_digests(None, storage)


@pytest.mark.parametrize("short", ["head", "whole"])
async def test_a_short_read_stops_the_sweep_before_any_delete(
    monkeypatch, short
) -> None:
    """A live manifest read short must not read as naming no files, then `--delete`."""
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from ge_api.services import content_store_sweep
    from ge_core.layer_manifest import LayerEntry, encode_layer_manifest

    live, purged, shared = ("sha256:" + value * 64 for value in "abc")
    manifests = {
        name: encode_layer_manifest([LayerEntry(path=path, digest=shared, size=3)])
        for name, path in ((live, "kept.txt"), (purged, "output.txt"))
    }
    storage = _MemoryStore(
        {live: len(manifests[live]), purged: len(manifests[purged]), shared: 3},
        manifests,
    )
    read = storage.get_prefix
    cut = len(b'{"entries":[') if short == "head" else len(manifests[live])

    async def get_prefix(digest, limit):
        """Fail one read of the live manifest the way the GCS adapter does."""
        if digest == live and limit == cut:
            raise ValueError(f"object prefix size does not match for {digest}")
        return await read(digest, limit)

    storage.get_prefix = get_prefix
    monkeypatch.setattr(
        content_store_sweep, "live_root_digests", AsyncMock(return_value={live})
    )
    monkeypatch.setattr(
        content_store_sweep,
        "_skill2env_evidence_digests",
        AsyncMock(return_value=set()),
    )
    job_id = uuid4()
    session = _purged_handle_session(job_id, _handle(job_id, agent=purged))

    with pytest.raises(ValueError, match="prefix size does not match"):
        await sweep_content_store(session, storage, delete=True, writers_stopped=True)

    assert storage.deleted == []


async def test_a_short_receipt_read_stops_the_sweep(monkeypatch) -> None:
    """A receipt read short must not read as naming nothing."""
    from unittest.mock import AsyncMock

    from ge_api.services import content_store_sweep

    receipt = "sha256:" + "a" * 64
    storage = _MemoryStore({receipt: 10}, {})
    storage.get_prefix = AsyncMock(
        side_effect=ValueError("object prefix size does not match")
    )
    monkeypatch.setattr(
        content_store_sweep, "live_root_digests", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        content_store_sweep,
        "_skill2env_evidence_digests",
        AsyncMock(return_value={receipt}),
    )

    with pytest.raises(ValueError, match="prefix size does not match"):
        await reachable_digests(None, storage)
