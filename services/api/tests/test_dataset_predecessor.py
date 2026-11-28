"""Exercise the worker's predecessor pin and the full publication path."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import rfc8785
import sqlalchemy as sa
from harbor_dataset_test_support import (
    PublisherFactory,
    publisher_for_session,
    read_canonical_projection,
    session_scope_for,
    validated_import,
    write_n_task_fixture,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import (
    canonical_two_task_fixture as canonical_two_task_fixture,
)
from harbor_dataset_test_support import (
    canonical_two_task_import as canonical_two_task_import,
)
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from temporalio.exceptions import ApplicationError

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    User,
)
from ge_api.services.harbor_dataset_import import ImportLimits, ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import SessionScope
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.identity import Role
from ge_orchestrator import dataset_predecessor
from ge_orchestrator.dataset_predecessor import (
    PredecessorCheckingPublisher,
    _Pin,
    _remember_predecessor,
)

TARGET = "sha256:" + "a" * 64


async def _new_run(
    session: AsyncSession, requested_by: str, digest: str, **values: object
) -> DatasetPipelineRun:
    """Create a publishing run with a creation cutoff after the test's base."""
    definition = DatasetPipelineDefinition(
        catalog_dataset_id=f"example/dataset-{uuid4()}",
        dataset_root="example",
        tasks_path="example/tasks",
        manifest_path="example/tasks/dataset.toml",
        task_index_path="example/task-index.json",
        source_id="example/source",
        source_revision="test",
        family="test",
        readiness="runnable",
        task_count=1,
        adapter_name="test",
        adapter_version="1",
        mapping_digest=TARGET,
        catalog_digest=TARGET,
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    run = DatasetPipelineRun(
        definition_id=definition.definition_id,
        requested_by=requested_by,
        conversion_identity=TARGET,
        manifest_digest=digest,
        status="running",
        stage="publish",
        created_at=datetime.now(UTC) + timedelta(seconds=1),
        **values,
    )
    session.add(run)
    await session.flush()
    return run


def _release(
    validated: ValidatedDatasetImport, version: str, *, description: str | None = None
) -> ValidatedDatasetImport:
    """Keep the same verified task snapshots under a different release."""
    manifest = validated.manifest
    fields = {"version": version}
    if description is not None:
        fields["description"] = description
    manifest = manifest.model_copy(
        update={"dataset": manifest.dataset.model_copy(update=fields)}
    )
    raw = rfc8785.dumps(manifest.model_dump(mode="json")) + b"\n"
    return replace(
        validated,
        manifest=manifest,
        manifest_bytes=raw,
        manifest_digest=digest_bytes(raw),
    )


async def _persisted_run(scope: SessionScope, run_id: UUID) -> DatasetPipelineRun:
    """Load an independent snapshot of the committed decision."""
    async with scope() as session:
        run = await session.get(DatasetPipelineRun, run_id, populate_existing=True)
        assert run is not None
        session.expunge(run)
        return run


async def test_concurrent_publish_attempts_keep_the_committed_winner(
    isolated_engine: AsyncEngine,
    canonical_import: ValidatedDatasetImport,
    tmp_path: Path,
) -> None:
    """Two PostgreSQL sessions compete and the loser returns the winning pin."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with sessions.begin() as session:
        session.add(User(user_id="predecessor-race", role=Role.ADMIN))
        await session.flush()
        base = _release(canonical_import, "1.0.0")
        publisher = publisher_for_session(
            session, "predecessor-race", storage=LocalFileStorage(tmp_path / "base")
        )
        assert (await publisher.publish(base)).status == "accepted"
        publication_id = await session.scalar(
            sa.select(CanonicalDatasetPublication.dataset_id).where(
                CanonicalDatasetPublication.manifest_digest == base.manifest_digest
            )
        )
        assert publication_id is not None
        winning_pin = _Pin(publication_id, base.manifest_digest)
        run = await _new_run(session, "predecessor-race", TARGET)

    loser_submitted = asyncio.Event()

    class ObservedSession(AsyncSession):
        """Signal when the second session begins its conditional write."""

        async def execute(self, statement, *args, **kwargs):
            """Submit the real SQL statement from the second contender."""
            loser_submitted.set()
            return await super().execute(statement, *args, **kwargs)

    loser_sessions = async_sessionmaker(isolated_engine, class_=ObservedSession)
    async with sessions.begin() as first:

        @asynccontextmanager
        async def winner_scope() -> AsyncIterator[AsyncSession]:
            """Hold the winning transaction until the contender starts."""
            yield first

        winner = await _remember_predecessor(
            winner_scope, run.run_id, TARGET, winning_pin
        )
        async with asyncio.TaskGroup() as group:
            loser = group.create_task(
                _remember_predecessor(loser_sessions.begin, run.run_id, TARGET, None)
            )
            async with asyncio.timeout(10):
                await loser_submitted.wait()
                await first.commit()

        assert winner == (winning_pin, "recorded")
        assert loser.result() == (winning_pin, "retained")
    stored = await _persisted_run(sessions.begin, run.run_id)
    assert stored.reuse_base_decided
    assert stored.reuse_base_dataset_id == winning_pin.dataset_id
    assert stored.reuse_base_manifest_digest == winning_pin.manifest_digest
    assert (stored.stage, stored.status) == ("publish", "running")


async def test_decision_updates_only_the_requested_run(
    session: AsyncSession, users: dict[str, str]
) -> None:
    """One PostgreSQL update leaves a matching sibling run undecided."""
    run = await _new_run(session, users["admin"], TARGET)
    sibling = DatasetPipelineRun(
        definition_id=run.definition_id,
        requested_by=run.requested_by,
        conversion_identity=run.conversion_identity,
        manifest_digest=run.manifest_digest,
        status=run.status,
        stage=run.stage,
    )
    session.add(sibling)
    await session.flush()
    run_id, sibling_id = run.run_id, sibling.run_id
    assert run_id != sibling_id
    connection = (await session.connection()).sync_connection
    rowcounts: list[int] = []

    def record_update(_connection, cursor, _statement, _parameters, context, _many):
        """Capture the real cursor's count before SQLAlchemy consumes RETURNING."""
        if context.isupdate:
            rowcounts.append(cursor.rowcount)

    scope = session_scope_for(session)
    sa.event.listen(connection, "after_cursor_execute", record_update)
    try:
        result = await _remember_predecessor(scope, run_id, TARGET, None)
    finally:
        sa.event.remove(connection, "after_cursor_execute", record_update)

    assert rowcounts == [1]
    assert result == (None, "recorded")
    assert (await _persisted_run(scope, run_id)).reuse_base_decided
    other = await _persisted_run(scope, sibling_id)
    assert (
        other.reuse_base_decided,
        other.reuse_base_dataset_id,
        other.reuse_base_manifest_digest,
    ) == (False, None, None)


@pytest.mark.parametrize("changed_target", [False, True])
async def test_conditional_write_cannot_change_a_finished_or_rebound_run(
    session: AsyncSession, users: dict[str, str], changed_target: bool
) -> None:
    """A stale validated manifest cannot change what this run will verify."""
    run = await _new_run(
        session,
        users["admin"],
        TARGET,
        finished_at=None if changed_target else datetime.now(UTC),
    )
    scope = session_scope_for(session)
    with pytest.raises(ApplicationError) as raised:
        await _remember_predecessor(
            scope,
            run.run_id,
            "sha256:" + "b" * 64 if changed_target else TARGET,
            None,
        )
    assert raised.value.type == (
        "pipeline_manifest_changed" if changed_target else "pipeline_run_finished"
    )
    assert not (await _persisted_run(scope, run.run_id)).reuse_base_decided


async def test_pin_preserves_publication_bytes_and_order_then_reopens_on_replay(
    session: AsyncSession,
    users: dict[str, str],
    canonical_two_task_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both accepted publications write the full target to an independent CAS."""
    scope = session_scope_for(session)
    target = _release(canonical_two_task_import, "1.0.1")
    target_task_bytes = max(
        task.resources.logical_bytes for task in target.manifest.tasks
    )
    worker_limits = ImportLimits.from_settings(
        SimpleNamespace(dataset_max_task_bytes=target_task_bytes)
    )
    original_limits = ImportLimits.from_settings(
        SimpleNamespace(dataset_max_task_bytes=target_task_bytes + 4096)
    )

    def pad_task(ordinal: int, raw: bytes) -> bytes:
        """Give the first older bundle a larger actual file inventory."""
        return raw + b"\n# " + b"legacy " * 200 if ordinal == 0 else raw + b"\n# base"

    older = write_n_task_fixture(tmp_path / "older-envelope", 2, edit=pad_task)
    with pytest.raises(AssertionError, match="resource_limit"):
        await validated_import(
            older, tmp_path / "rejected-snapshots", limits=worker_limits
        )
    validated = await validated_import(
        older, tmp_path / "older-snapshots", limits=original_limits
    )
    base = _release(validated, "1.0.0", description="Legacy metadata. " * 100)
    assert base.manifest.tasks[0].resources.logical_bytes > worker_limits.max_task_bytes
    assert len(base.manifest_bytes) > len(target.manifest_bytes)
    limits = replace(worker_limits, max_manifest_bytes=len(target.manifest_bytes))
    base_storage = LocalFileStorage(tmp_path / "base")
    accepted = await publisher_factory(base_storage).publish(base)
    base_row = await read_canonical_projection(
        session, accepted.dataset_identity, base_storage
    )
    base_id = base_row.publication.dataset_id
    observations = []
    for has_base in (False, True):
        savepoint = await session.begin_nested()
        storage = LocalFileStorage(tmp_path / f"target-{has_base}")
        if has_base:
            await storage.put_bytes(base.manifest_bytes)
        run = await _new_run(session, users["admin"], target.manifest_digest)
        run_id = run.run_id
        publisher = publisher_factory(storage)
        wrapper = PredecessorCheckingPublisher(publisher, scope, storage, limits, run)
        if not has_base:

            async def fail_read(digest: str, max_bytes: int) -> bytes:
                """Inject a retryable filesystem read error."""
                raise OSError(errno.EIO, "injected manifest read failure")

            with monkeypatch.context() as midway:
                midway.setattr(storage, "get_prefix", fail_read)
                with pytest.raises(OSError, match="injected manifest read failure"):
                    await wrapper.publish(target)
            assert not (await _persisted_run(scope, run_id)).reuse_base_decided
            assert not publisher.publish_reached

        report = await wrapper.publish(target)
        assert report.status == "accepted"
        resolved = await _persisted_run(scope, run_id)
        assert resolved.reuse_base_decided
        assert resolved.reuse_base_dataset_id == (base_id if has_base else None)
        assert resolved.reuse_base_manifest_digest == (
            base.manifest_digest if has_base else None
        )
        projection = await read_canonical_projection(
            session, report.dataset_identity, storage
        )
        observations.append(
            (
                await storage.get_bytes(projection.publication.manifest_digest),
                [
                    await storage.get_bytes(record.digest)
                    for record in target.manifest.objects
                ],
                [(item.ordinal, item.task_digest) for item in projection.tasks],
            )
        )

        # A restarted worker reloads the saved decision. Later availability of
        # the pre-pin missing manifest cannot change the explicit full decision.
        if not has_base:
            await storage.put_bytes(base.manifest_bytes)
        replay = PredecessorCheckingPublisher(
            publisher_factory(storage),
            scope,
            storage,
            limits,
            resolved,
            replay=True,
        )
        assert (await replay.publish(target)).status == "duplicate"
        assert (
            await _persisted_run(scope, run_id)
        ).reuse_base_dataset_id == resolved.reuse_base_dataset_id
        legacy = await _new_run(
            session,
            users["admin"],
            target.manifest_digest,
            publication_dataset_id=projection.publication.dataset_id,
        )
        legacy_id = legacy.run_id
        assert await _remember_predecessor(
            scope,
            legacy_id,
            target.manifest_digest,
            _Pin(base_id, base.manifest_digest),
        ) == (None, "legacy")

        async def forbidden_read(digest: str, max_bytes: int) -> bytes:
            """Fail if legacy replay tries to read predecessor bytes."""
            raise AssertionError("legacy replay reopened a predecessor")

        with monkeypatch.context() as during_legacy:
            during_legacy.setattr(storage, "get_prefix", forbidden_read)
            legacy_replay = PredecessorCheckingPublisher(
                publisher_factory(storage),
                scope,
                storage,
                limits,
                legacy,
                replay=True,
            )
            assert (await legacy_replay.publish(target)).status == "duplicate"
        assert not (await _persisted_run(scope, legacy_id)).reuse_base_decided

        if has_base:
            storage._path_for(base.manifest_digest).write_bytes(b"corrupt predecessor")
            with pytest.raises(ApplicationError) as raised:
                await replay.publish(target)
            assert raised.value.type == "pipeline_reuse_base_invalid"
            await storage.delete(base.manifest_digest)
            with pytest.raises(ApplicationError) as raised:
                await replay.publish(target)
            assert raised.value.type == "pipeline_reuse_base_missing"
        await savepoint.rollback()

    assert observations[0] == observations[1]
    assert observations[0][0] == target.manifest_bytes
    assert [ordinal for ordinal, _ in observations[0][2]] == [0, 1]


async def test_predecessor_manifest_over_the_hard_cap_refuses(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read at most the independent cap plus its overflow byte."""
    base = _release(canonical_import, "1.0.0")
    target = _release(canonical_import, "1.0.1")
    storage = LocalFileStorage(tmp_path / "cap")
    assert (await publisher_factory(storage).publish(base)).status == "accepted"
    run = await _new_run(session, users["admin"], target.manifest_digest)
    run_id = run.run_id
    scope = session_scope_for(session)
    publisher = publisher_factory(storage)
    wrapper = PredecessorCheckingPublisher(
        publisher, scope, storage, ImportLimits(), run
    )
    hard_cap = len(base.manifest_bytes) - 1
    monkeypatch.setattr(
        dataset_predecessor,
        "_PREDECESSOR_MANIFEST_HARD_CAP_BYTES",
        hard_cap,
        raising=False,
    )
    real_get_prefix = storage.get_prefix
    read_limits: list[int] = []

    async def record_read(digest: str, max_bytes: int) -> bytes:
        """Record the byte bound the storage port receives."""
        read_limits.append(max_bytes)
        return await real_get_prefix(digest, max_bytes)

    monkeypatch.setattr(storage, "get_prefix", record_read)
    with pytest.raises(ApplicationError) as raised:
        await wrapper.publish(target)
    assert raised.value.type == "pipeline_reuse_base_invalid"
    assert read_limits == [hard_cap + 1]
    assert not publisher.publish_reached
    assert not (await _persisted_run(scope, run_id)).reuse_base_decided


async def test_predecessor_created_at_run_cutoff_is_ineligible(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
    publisher_factory: PublisherFactory,
    tmp_path: Path,
) -> None:
    """A compatible release at the exact creation cutoff yields full."""
    base = _release(canonical_import, "1.0.0")
    target = _release(canonical_import, "1.0.1")
    storage = LocalFileStorage(tmp_path / "cutoff")
    assert (await publisher_factory(storage).publish(base)).status == "accepted"
    run = await _new_run(session, users["admin"], target.manifest_digest)
    run_id = run.run_id
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.manifest_digest == base.manifest_digest)
        .values(created_at=run.created_at)
    )
    scope = session_scope_for(session)
    wrapper = PredecessorCheckingPublisher(
        publisher_factory(storage), scope, storage, ImportLimits(), run
    )
    assert (await wrapper.publish(target)).status == "accepted"
    stored = await _persisted_run(scope, run_id)
    assert stored.reuse_base_decided
    assert (stored.reuse_base_dataset_id, stored.reuse_base_manifest_digest) == (
        None,
        None,
    )
