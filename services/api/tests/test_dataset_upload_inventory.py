"""Recovery across lost acknowledgements, stale objects and interrupted workers."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.services.dataset_upload_inventory import UploadInventory
from ge_api.services.harbor_dataset_import import HarborDatasetManifestV1, ObjectRecord
from ge_core.layer_manifest import digest_bytes
from ge_core.storage_stream import CorruptObject, VerifyingReader

HEADER = digest_bytes(b"manifest")


def _manifest(count: int) -> HarborDatasetManifestV1:
    """Give each synthetic object a distinct content address."""
    return HarborDatasetManifestV1.model_construct(
        apps=(),
        objects=tuple(
            ObjectRecord(
                digest=digest_bytes(i.to_bytes(4)),
                size_bytes=4,
                kind="blob",
                content_type=None,
            )
            for i in range(count)
        ),
    )


def _inventory(storage, session, digest=HEADER):
    """Use a mock database but the real SQL statements and proof verifier."""

    @asynccontextmanager
    async def sessions():
        """Each checkout ends before storage resumes."""
        yield session

    return UploadInventory(storage, sessions, digest)


def _compiled(statement):
    """Compile against the PostgreSQL dialect, including UPDATE FROM."""
    return statement.compile(dialect=postgresql.dialect())


async def test_worker_loss_after_1999_of_2000_receipts() -> None:
    """Recovery finds the one deleted or missing key, including unflushed PUTs."""
    manifest = _manifest(2000)
    live = {obj.digest: i + 1 for i, obj in enumerate(manifest.objects[:-1])}
    storage = Mock(
        generation_namespace="bucket",
        available_generations=AsyncMock(return_value=live),
    )
    session = AsyncMock()
    session.scalar.return_value = 2000
    rows = [(digest, version, 4) for digest, version in sorted(live.items())]
    session.execute.side_effect = [rows[:1000], rows[1000:], None, None, None, None]
    inventory = _inventory(storage, session)
    recovered = await inventory.recover(manifest)
    assert recovered == frozenset(live)
    assert {obj.digest for obj in manifest.objects} - recovered == {
        manifest.objects[-1].digest
    }
    storage.open_generation_reader.assert_not_called()
    updates = [_compiled(call.args[0]) for call in session.execute.await_args_list[2:]]
    assert len(updates) == 4
    missing = next(
        update
        for update in updates
        if manifest.objects[-1].digest in update.params.values()
    )
    assert "FROM (VALUES" in str(missing)
    assert "IS DISTINCT FROM" in str(missing)


@pytest.mark.parametrize("corrupt", [False, True])
async def test_lost_put_reply_verifies_unproven_generation(corrupt: bool) -> None:
    """A successful create can be proven without retransmitting its body."""
    manifest = _manifest(1)
    digest = manifest.objects[0].digest
    live = {digest: 7}
    storage = Mock(
        generation_namespace="bucket",
        upload_concurrency=1,
        available_generations=AsyncMock(return_value=live),
        object_generations=AsyncMock(return_value=live),
    )
    data = b"oops" if corrupt else bytes(4)
    storage.open_generation_reader.return_value = VerifyingReader(
        lambda start, end: data[start : end + 1], digest=digest, size=4, chunk_bytes=2
    )
    session = AsyncMock()
    session.scalar.return_value = 1
    session.execute.return_value = []
    inventory = _inventory(storage, session)
    if corrupt:
        with pytest.raises(CorruptObject):
            await inventory.recover(manifest)
        assert session.execute.await_count == 1
    else:
        assert await inventory.recover(manifest) == frozenset(live)
        assert session.execute.await_args_list[1].args[1] == [
            dict(namespace="bucket", digest=digest, generation=7, size_bytes=4)
        ]
    storage.open_generation_reader.assert_called_once_with(
        digest, expected_size=4, generation=7
    )
    storage.put_file.assert_not_called()


@pytest.mark.parametrize("error", [TimeoutError, asyncio.CancelledError])
async def test_partial_attempt_flushes_distinct_receipts_on_exit(error) -> None:
    """A later transfer failure preserves the earlier object exactly once."""
    manifest = _manifest(2)
    first, second = manifest.objects
    storage = Mock(generation_namespace="bucket")

    @contextmanager
    def observe(callback):
        """Expose the callback while the publisher has it installed."""
        storage.record = callback
        yield

    storage.upload_receipts = observe
    session = AsyncMock()
    session.scalar.return_value = HEADER
    inventory = _inventory(storage, session)
    with pytest.raises(error):
        async with inventory.recording(uuid4(), manifest):
            await storage.record(HEADER, 10)
            await storage.record(first.digest, 4)
            await storage.record(first.digest, 4)
            raise error()
    binding, declaration, checkpoint = session.execute.await_args_list
    assert "ON CONFLICT" in str(_compiled(binding.args[0]))
    assert len(declaration.args[1]) == 2
    update = _compiled(checkpoint.args[0])
    assert "confirmed_at IS NULL" in str(update)
    assert [first.digest] in update.params.values()
    assert [second.digest] not in update.params.values()


async def test_legacy_or_different_inventory_does_not_reuse() -> None:
    """A different bucket or manifest must miss the scoped inventory."""
    storage = Mock(generation_namespace="new-bucket")
    digest = digest_bytes(b"changed")
    session = AsyncMock()
    session.scalar.return_value = 0
    inventory = _inventory(storage, session, digest)
    assert await inventory.recover(_manifest(2)) is None
    query = session.scalar.await_args.args[0]
    assert isinstance(query, sa.Select)
    assert set(_compiled(query).params.values()) == {"new-bucket", digest}
    storage.available_generations.assert_not_called()
    session.scalar.return_value = HEADER
    with pytest.raises(CorruptObject):
        await inventory.declare(uuid4(), _manifest(2))


def test_inventory_object_kinds_match_manifest() -> None:
    """Constrain durable object types to exactly those V1 can emit."""
    import re
    from typing import get_args

    from ge_api.db.tables import DatasetUploadObject

    checks = {
        check.name: str(check.sqltext)
        for check in DatasetUploadObject.__table__.constraints
        if isinstance(check, sa.CheckConstraint)
    }
    clause = checks["ck_dataset_upload_objects_kind_known"]
    assert set(re.findall(r"'([^']+)'", clause)) == set(
        get_args(ObjectRecord.model_fields["kind"].annotation)
    )


async def test_claim_skips_live_leases_and_settlement_is_fenced() -> None:
    """A late or interrupted writer can update only rows it still owns."""
    token = uuid4()
    session = AsyncMock()
    session.scalars.return_value = ["a", "b", "c"]
    inv = _inventory(Mock(generation_namespace="bucket"), session)
    owned = await inv.claim(("a", "b", "c", "d"), token)
    assert owned == {"a", "b", "c"}
    query = _compiled(session.scalars.await_args.args[0])
    assert "FOR UPDATE SKIP LOCKED" in str(query)
    assert "retry_at <= now()" in str(query) and "claim_until <= now()" in str(query)
    await inv.settle(token, {"a"}, {"b": "ConnectionError"}, keys=owned, deferred={"b"})
    good, bad, released = (
        _compiled(call.args[0]) for call in session.execute.await_args_list
    )
    for update, key in zip((good, bad, released), ("a", "b", "c"), strict=True):
        assert update.params["digest_1"] == [key]
        assert token in update.params.values()
        assert "dataset_upload_objects.claim_id =" in str(update).split("WHERE")[1]
    assert "confirmed_at=now()" in str(good)
    assert "ConnectionError" in bad.params.values()
    assert "retry_at=CASE" in str(bad)
    assert "attempts" not in str(released)


@pytest.mark.parametrize("missing_header", [True, False])
async def test_finalize_requires_live_header_and_all_layers(
    missing_header: bool,
) -> None:
    """A receipt cannot hide a missing object, including the separate header."""
    manifest = _manifest(1)
    (obj,) = manifest.objects
    live = {obj.digest: 3} if missing_header else {HEADER: 4}
    storage = Mock(
        generation_namespace="bucket",
        available_generations=AsyncMock(return_value=live),
    )
    session = AsyncMock()
    session.execute.side_effect = [
        [(obj.digest, obj.size_bytes, obj.kind)],
        [(obj.digest, 3, 4)] if missing_header else [(HEADER, 4, 8)],
        None,
    ]
    inventory = _inventory(storage, session)
    assert await inventory.outstanding(manifest, header_size=8) == (
        {HEADER} if missing_header else {obj.digest}
    )
    storage.available_generations.assert_awaited_once_with({obj.digest: 4, HEADER: 8})
    storage.open_generation_reader.assert_not_called()
    assert HEADER not in [
        value
        for key, value in _compiled(session.execute.await_args.args[0]).params.items()
        if key.startswith("param_")
    ]


async def test_finalize_refuses_stale_declaration_before_reading_storage() -> None:
    """Counting rows alone misses an incompatible prior declaration."""
    manifest = _manifest(1)
    storage = Mock(generation_namespace="bucket")
    session = AsyncMock()
    session.execute.return_value = [(manifest.objects[0].digest, 5, "blob")]
    with pytest.raises(CorruptObject, match="inventory"):
        await _inventory(storage, session).outstanding(manifest, header_size=8)
    storage.available_generations.assert_not_called()


@pytest.mark.parametrize("change", ["deleted", "resized", "unchanged"])
async def test_generation_changed_during_cold_read_vs_corrupt_bytes(
    change: str,
) -> None:
    """An invalidated generation is recoverable, an unchanged bad hash is not."""
    manifest = _manifest(1)
    digest = manifest.objects[0].digest
    live = {digest: 7}
    storage = Mock(
        generation_namespace="bucket",
        upload_concurrency=1,
        available_generations=AsyncMock(
            side_effect=[
                live,
                {
                    "deleted": {},
                    "resized": CorruptObject("wrong size"),
                    "unchanged": live,
                }[change],
            ]
        ),
    )
    storage.open_generation_reader.side_effect = CorruptObject("generation unavailable")
    session = AsyncMock()
    session.scalar.return_value = 1
    session.execute.return_value = []
    with pytest.raises(CorruptObject if change == "unchanged" else OSError):
        await _inventory(storage, session).recover(manifest)


async def test_upload_projection_uses_rows_and_verified_generations() -> None:
    """Retries recompute unique receipts from storage facts for only this run."""
    run_id = uuid4()
    session = AsyncMock()
    inv = _inventory(Mock(generation_namespace="bucket"), session)
    inv.run_id = run_id
    await inv._project(session)
    lock, write = session.execute.await_args_list
    assert "FOR UPDATE" in str(lock.args[0])
    query = _compiled(write.args[0])
    assert "generation IS NOT NULL" in str(query)
    assert "upload_progress" in str(query)
    assert "ORDER BY" in str(query)
    assert {
        run_id,
        HEADER,
        "bucket",
        "verified_bytes",
        "pending",
        "failed_digest",
    } <= set(query.params.values())


async def test_a_failed_progress_summary_leaves_receipts_committed() -> None:
    """Presentation failures cannot invalidate a batch of uploads."""
    session = AsyncMock()
    inv = _inventory(Mock(generation_namespace="bucket"), session)
    inv.run_id = uuid4()
    inv._project = AsyncMock(side_effect=TimeoutError)
    await inv.settle(uuid4(), {HEADER}, {}, keys={HEADER}, deferred=set())
    session.execute.assert_awaited_once()
    inv._project.assert_awaited_once()


@pytest.mark.parametrize("recover", [True, False])
async def test_storage_timeout_is_deferred_during_inventory_reads(recover) -> None:
    """A temporary listing failure can outlast the first delayed resume."""
    manifest = _manifest(1)
    storage = Mock(
        generation_namespace="bucket",
        available_generations=AsyncMock(side_effect=TimeoutError()),
    )
    storage.is_transient.side_effect = lambda exc: isinstance(exc, TimeoutError)
    session = AsyncMock()
    session.scalar.return_value = 1
    session.execute.return_value = [
        (r.digest, r.size_bytes, r.kind) for r in manifest.objects
    ]
    inv = _inventory(storage, session)
    with pytest.raises(OSError, match="inventory unavailable"):
        if recover:
            await inv.recover(manifest)
        else:
            await inv.outstanding(manifest, header_size=1)
