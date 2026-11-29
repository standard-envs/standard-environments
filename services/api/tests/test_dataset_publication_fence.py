"""A run may commit a publication only while its pipeline row is unfinished."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from harbor_dataset_test_support import (
    admin_principal,
    committed_session_scope,
    read_import_attempts,
    session_scope_for,
    valid_storage,
    validated_import,
    write_unique_fixture,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from test_dataset_pipelines_api import _finish_run, _started_run
from test_dataset_sparse_publication import _version
from test_harbor_dataset_license_update import _revise_manifest

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    Dataset,
    DatasetPipelineDefinition,
    DatasetPipelineRun,
    User,
)
from ge_api.db.tables import (
    Task as TaskRow,
)
from ge_api.services.dataset_pipelines import request_cancel
from ge_api.services.harbor_dataset_publish import (
    ImportReport,
    PostgresDatasetPublisher,
)
from ge_core.ports.identity import Role
from ge_core.ports.storage import ObjectStorage, StoredObject

race_database = concurrency.race_database


class ParkingPublisher(PostgresDatasetPublisher):
    """Hold the final transaction after all publication writes have been flushed."""

    def __init__(
        self,
        *,
        parked: asyncio.Event,
        release: asyncio.Event,
        **kwargs: object,
    ) -> None:
        """Keep the publish transaction open after its relational writes."""
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.parked = parked
        self.release = release
        self.lock_window_ms: float | None = None

    async def _take_run_write_fence(self, session: AsyncSession) -> None:
        """Pause after the final locking read and measure the commit boundary."""
        await super()._take_run_write_fence(session)
        locked_at = time.perf_counter()

        def committed(_session: Session) -> None:
            """Record the elapsed row-lock window after the transaction commits."""
            self.lock_window_ms = (time.perf_counter() - locked_at) * 1000

        event.listen(session.sync_session, "after_commit", committed, once=True)
        self.parked.set()
        await self.release.wait()


def _publisher(
    session,
    user_id: str,
    *,
    run_id: UUID | None = None,
    storage: ObjectStorage | None = None,
) -> PostgresDatasetPublisher:
    """Construct a publisher for one principal and optional pipeline run."""
    return PostgresDatasetPublisher(
        principal=admin_principal(user_id),
        storage=storage or valid_storage(),
        session_scope=session_scope_for(session),
        allow_legacy_unclassified=True,
        **({} if run_id is None else {"run_id": run_id}),
    )


async def _versions(tmp_path: Path):
    """Create validated old and new versions with distinct task bytes."""
    old_fixture, _ = _version(tmp_path / "old", "1.0.0")
    new_fixture, _ = _version(tmp_path / "new", "1.0.1", change_bytes=True)
    return (
        await validated_import(old_fixture, tmp_path / "keep-old"),
        await validated_import(new_fixture, tmp_path / "keep-new"),
    )


async def _seed_running_run(
    factory: async_sessionmaker[AsyncSession], user_id: str
) -> UUID:
    """Create an admin, pipeline definition, and running row in a real database."""
    run_id = uuid4()
    definition_id = uuid4()
    async with factory() as seed:
        seed.add(User(user_id=user_id, role=Role.ADMIN, display_name="T95 test"))
        await seed.flush()
        seed.add(
            DatasetPipelineDefinition(
                definition_id=definition_id,
                catalog_dataset_id=f"t95/{uuid4().hex}",
                dataset_root="t95",
                tasks_path="t95/tasks",
                manifest_path="t95/tasks/dataset.toml",
                task_index_path="t95/task-index.json",
                source_id="t95/source",
                source_revision="a" * 40,
                family="t95",
                readiness="runnable",
                task_count=1,
                adapter_name="t95",
                adapter_version="1",
                mapping_digest="sha256:" + "b" * 64,
                catalog_digest="sha256:" + "c" * 64,
                blocked_reasons=[],
            )
        )
        await seed.flush()
        seed.add(
            DatasetPipelineRun(
                run_id=run_id,
                definition_id=definition_id,
                requested_by=user_id,
                status="running",
                stage="publish",
                conversion_identity="sha256:" + "d" * 64,
                started_at=sa.func.now(),
            )
        )
        await seed.commit()
    return run_id


async def test_finished_run_cannot_publish_older_content_or_block_a_later_attempt(
    session, users, tmp_path: Path
) -> None:
    """Reject stale bytes and keep the newer version latest."""
    old, new = await _versions(tmp_path)
    old_run = await _started_run(session, users["admin"])
    await _finish_run(session, old_run.run_id, status="cancelled", stage="complete")

    new_run = await _started_run(session, users["admin"])
    accepted_new = await _publisher(
        session, users["admin"], run_id=new_run.run_id
    ).publish(new)
    assert accepted_new.status == "accepted"

    refused_old = await _publisher(
        session, users["admin"], run_id=old_run.run_id
    ).publish(old)
    assert refused_old.status == "refused"
    assert [item.code for item in refused_old.diagnostics] == [
        "publication_run_finished"
    ]

    old_task = old.tasks[0].record
    new_task = new.tasks[0].record
    latest = await session.scalar(
        sa.select(TaskRow)
        .where(
            TaskRow.org == new_task.harbor_name.split("/", 1)[0],
            TaskRow.name == new_task.harbor_name.split("/", 1)[1],
        )
        .order_by(TaskRow.version.desc())
        .limit(1)
    )
    stale = await session.scalar(
        sa.select(TaskRow).where(TaskRow.digest == old_task.bundle_digest)
    )
    assert latest is not None and latest.digest == new_task.bundle_digest
    assert stale is None


async def test_refused_attempt_does_not_block_a_later_live_run_of_the_same_manifest(
    session, users, tmp_path: Path
) -> None:
    """A refusal receipt for a finished run does not prevent a live retry."""
    old, _ = await _versions(tmp_path)
    finished_run = await _started_run(session, users["admin"])
    await _finish_run(
        session, finished_run.run_id, status="cancelled", stage="complete"
    )

    refused = await _publisher(
        session, users["admin"], run_id=finished_run.run_id
    ).publish(old)
    assert refused.status == "refused"
    assert [item.code for item in refused.diagnostics] == ["publication_run_finished"]

    retry_run = await _started_run(session, users["admin"])
    accepted = await _publisher(
        session, users["admin"], run_id=retry_run.run_id
    ).publish(old)
    assert accepted.status == "accepted"


async def test_duplicate_receipt_refuses_if_run_finishes_after_precheck(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse a duplicate when cancellation wins before its receipt commits."""
    old, _ = await _versions(tmp_path)
    await _publisher(session, users["admin"]).publish(old)
    run = await _started_run(session, users["admin"])
    publisher = _publisher(session, users["admin"], run_id=run.run_id)
    record_terminal = publisher.record_terminal
    finished = False

    async def finish_before_duplicate_receipt(
        report: ImportReport, dataset_id: UUID | None = None
    ) -> ImportReport:
        """Finish the run after precheck and before the duplicate receipt."""
        nonlocal finished
        if report.status == "duplicate" and not finished:
            finished = True
            await _finish_run(session, run.run_id, status="cancelled", stage="complete")
        return await record_terminal(report, dataset_id)

    monkeypatch.setattr(publisher, "record_terminal", finish_before_duplicate_receipt)

    report = await publisher.publish(old)

    assert finished
    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["publication_run_finished"]
    attempts = await read_import_attempts(session, old.manifest_digest)
    assert [attempt.status for attempt in attempts] == ["accepted", "refused"]


async def test_live_run_can_publish(session, users, tmp_path: Path) -> None:
    """Allow a run whose row remains unfinished to publish."""
    old, _ = await _versions(tmp_path)
    run = await _started_run(session, users["admin"])

    report = await _publisher(session, users["admin"], run_id=run.run_id).publish(old)

    assert report.status == "accepted"


@pytest.mark.parametrize("license_update", [False, True], ids=["publish", "license"])
async def test_run_fence_read_is_last_sql_before_commit(
    race_database: str,
    tmp_path: Path,
    license_update: bool,
) -> None:
    """Keep every run-bound write before the final locking read."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"t95-fence-order-{uuid4().hex[:10]}"
    run_id = await _seed_running_run(factory, user_id)
    fixture = write_unique_fixture(tmp_path / "source", uuid4().hex[:10])
    validated = await validated_import(fixture, tmp_path / "keep")
    storage = valid_storage()
    post_fence_sql: list[str] = []
    fence_reads = 0
    commits = 0
    try:
        session_scope = committed_session_scope(engine)

        def make_publisher(run_bound: bool) -> PostgresDatasetPublisher:
            """Use real commits so the SQL watch ends at COMMIT."""
            return PostgresDatasetPublisher(
                principal=admin_principal(user_id),
                storage=storage,
                session_scope=session_scope,
                allow_legacy_unclassified=True,
                **({"run_id": run_id} if run_bound else {}),
            )

        if license_update:
            first = await make_publisher(False).publish(validated)
            assert first.status == "accepted"
            validated = _revise_manifest(
                validated,
                provenance_update={
                    "license_expression": "MIT",
                    "license_source": "urn:ge:t95:license-fence-order",
                },
            )

        after_fence: set[int] = set()

        def capture_sql(connection, _cursor, statement, _params, _context, _many):
            """Record any statement sent after FOR SHARE and before commit."""
            nonlocal fence_reads
            normalized = statement.upper()
            connection_id = id(connection)
            if "DATASET_PIPELINE_RUNS" in normalized and "FOR SHARE" in normalized:
                fence_reads += 1
                after_fence.add(connection_id)
            elif connection_id in after_fence:
                if not normalized.lstrip().startswith(("COMMIT", "ROLLBACK")):
                    post_fence_sql.append(statement)

        def end_transaction(connection) -> None:
            """Stop observing this connection at its transaction boundary."""
            nonlocal commits
            connection_id = id(connection)
            if connection_id in after_fence:
                commits += 1
                after_fence.remove(connection_id)

        event_target = engine.sync_engine
        event.listen(event_target, "before_cursor_execute", capture_sql)
        event.listen(event_target, "commit", end_transaction)
        event.listen(event_target, "rollback", end_transaction)
        try:
            report = await make_publisher(True).publish(validated)
        finally:
            event.remove(event_target, "before_cursor_execute", capture_sql)
            event.remove(event_target, "commit", end_transaction)
            event.remove(event_target, "rollback", end_transaction)
    finally:
        await engine.dispose()

    assert report.status == "accepted"
    assert (fence_reads, commits, after_fence) == (1, 1, set())
    assert post_fence_sql == []


async def test_run_finishing_before_canonical_commit_refuses_and_rolls_back(
    race_database: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback canonical rows when cancellation wins just before the final fence."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"t95-fence-cancel-{uuid4().hex[:10]}"
    run_id = await _seed_running_run(factory, user_id)
    fixture = write_unique_fixture(tmp_path / "source", uuid4().hex[:10])
    validated = await validated_import(fixture, tmp_path / "keep")
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(user_id),
        storage=valid_storage(),
        session_scope=committed_session_scope(engine),
        allow_legacy_unclassified=True,
        run_id=run_id,
    )
    real_take_fence = publisher._take_run_write_fence
    finished = False

    async def finish_before_fence(session: AsyncSession) -> None:
        """Commit cancellation after publication writes but before the row lock."""
        nonlocal finished
        async with factory() as finisher:
            await _finish_run(finisher, run_id, status="cancelled", stage="complete")
        finished = True
        await real_take_fence(session)

    monkeypatch.setattr(publisher, "_take_run_write_fence", finish_before_fence)
    try:
        report = await publisher.publish(validated)
        async with factory() as check:
            run = await check.get(DatasetPipelineRun, run_id)
            publication = await check.scalar(
                sa.select(CanonicalDatasetPublication).where(
                    CanonicalDatasetPublication.name == validated.manifest.dataset.name,
                    CanonicalDatasetPublication.version
                    == validated.manifest.dataset.version,
                )
            )
            dataset = await check.scalar(
                sa.select(Dataset).where(
                    Dataset.name == validated.manifest.dataset.name,
                    Dataset.version == validated.manifest.dataset.version,
                )
            )
            task = await check.scalar(
                sa.select(TaskRow).where(
                    TaskRow.digest == validated.tasks[0].record.bundle_digest
                )
            )
            attempts = await read_import_attempts(check, validated.manifest_digest)
    finally:
        await engine.dispose()

    assert finished
    assert run is not None and run.status == "cancelled" and run.finished_at is not None
    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["publication_run_finished"]
    assert publication is dataset is task is None
    assert [attempt.status for attempt in attempts] == ["refused"]


async def test_missing_run_refuses_publication(session, users, tmp_path: Path) -> None:
    """Fail closed when the publisher's run row is absent."""
    old, _ = await _versions(tmp_path)

    report = await _publisher(session, users["admin"], run_id=uuid4()).publish(old)

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["publication_run_finished"]


async def test_finished_run_refuses_a_license_only_update(
    session, users, canonical_import, monkeypatch
) -> None:
    """Keep a finished run from committing a license metadata change."""
    storage = valid_storage()
    first = await _publisher(session, users["admin"], storage=storage).publish(
        canonical_import
    )
    assert first.status == "accepted"
    relicensed = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": "MIT",
            "license_source": "urn:ge:t95:license",
        },
    )
    run = await _started_run(session, users["admin"])
    publisher = _publisher(session, users["admin"], run_id=run.run_id, storage=storage)
    precheck = await publisher.precheck(relicensed)
    assert precheck.metadata_updated
    real_put_bytes = storage.put_bytes

    async def finish_during_manifest_upload(
        data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        """Finish the run after precheck but before the license transaction."""
        await _finish_run(session, run.run_id, status="cancelled", stage="complete")
        return await real_put_bytes(data, content_type=content_type)

    monkeypatch.setattr(storage, "put_bytes", finish_during_manifest_upload)

    report = await publisher.publish(relicensed)

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["publication_run_finished"]
    publication = await session.scalar(sa.select(CanonicalDatasetPublication))
    assert publication is not None
    assert publication.license_expression == "UNKNOWN"


async def test_runless_cli_publish_remains_unfenced(
    session, users, tmp_path: Path
) -> None:
    """Preserve the run-less publisher used by the CLI."""
    old, _ = await _versions(tmp_path)

    report = await _publisher(session, users["admin"]).publish(old)

    assert report.status == "accepted"


async def test_finishing_update_waits_for_the_publication_commit(
    race_database: str, tmp_path: Path
) -> None:
    """Prove a finishing update waits while the publication holds FOR SHARE."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    parked = asyncio.Event()
    release = asyncio.Event()
    publication = None
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"t95-fence-{uuid4().hex[:10]}"
    run_id = await _seed_running_run(factory, user_id)
    fixture = write_unique_fixture(tmp_path / "race", uuid4().hex[:10])
    old = await validated_import(fixture, tmp_path / "keep-race")

    try:
        publisher = ParkingPublisher(
            parked=parked,
            release=release,
            principal=admin_principal(user_id),
            storage=valid_storage(),
            session_scope=committed_session_scope(engine),
            allow_legacy_unclassified=True,
            run_id=run_id,
        )
        publication = asyncio.create_task(publisher.publish(old))
        async with asyncio.timeout(60):
            await parked.wait()
            async with factory() as probe:
                with pytest.raises(DBAPIError) as caught:
                    await probe.execute(
                        sa.select(DatasetPipelineRun.run_id)
                        .where(DatasetPipelineRun.run_id == run_id)
                        .with_for_update(nowait=True)
                    )
                assert getattr(caught.value.orig, "sqlstate", None) == "55P03"
                await probe.rollback()
            async with factory() as finishing:
                await finishing.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                with pytest.raises(DBAPIError) as blocked:
                    await finishing.execute(
                        sa.update(DatasetPipelineRun)
                        .where(DatasetPipelineRun.run_id == run_id)
                        .values(
                            status="cancelled",
                            stage="complete",
                            finished_at=sa.func.now(),
                        )
                    )
                assert getattr(blocked.value.orig, "sqlstate", None) == "55P03"
                await finishing.rollback()
                release.set()
                await publication
                await finishing.execute(
                    sa.update(DatasetPipelineRun)
                    .where(DatasetPipelineRun.run_id == run_id)
                    .values(
                        status="cancelled",
                        stage="complete",
                        finished_at=sa.func.now(),
                    )
                )
                await finishing.commit()
            assert publisher.lock_window_ms is not None
            print(f"publication run-row lock window: {publisher.lock_window_ms:.2f} ms")
    finally:
        release.set()
        if publication is not None:
            await asyncio.gather(publication, return_exceptions=True)
        await engine.dispose()


@contextmanager
def _watched_sql(engine: AsyncEngine) -> Iterator[list[str]]:
    """Collect every statement the engine sends while the block runs."""
    statements: list[str] = []

    def capture(_connection, _cursor, statement, _params, _context, _many) -> None:
        """Record one statement as it is sent."""
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)


async def test_cancel_writes_set_no_lock_timeout(race_database: str) -> None:
    """A cancel and the close it finds write the run row with no lock timeout."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    run_id = await _seed_running_run(factory, f"t95-nolock-{uuid4().hex[:10]}")

    class ClosedWorkflow:
        """Accept the cancel and report the execution closed cancelled."""

        async def cancel(self, *, workflow_id: str) -> None:
            """Accept the cancellation."""

        async def closed_status(self, *, workflow_id: str) -> str:
            """Report the execution closed cancelled."""
            return "canceled"

    try:
        with _watched_sql(engine) as statements:
            async with factory() as session:
                run = await request_cancel(session, ClosedWorkflow(), run_id=run_id)
    finally:
        await engine.dispose()

    run_updates = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("UPDATE DATASET_PIPELINE_RUNS")
    ]
    assert run.status == "cancelled"
    assert len(run_updates) == 2
    assert not [s for s in statements if "lock_timeout" in s.lower()]


async def test_run_bound_duplicate_receipt_sets_no_lock_timeout(
    race_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt a run-bound publisher writes for a duplicate sets no lock timeout."""
    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user_id = f"t95-nolock-dup-{uuid4().hex[:10]}"
    run_id = await _seed_running_run(factory, user_id)
    validated = await validated_import(
        write_unique_fixture(tmp_path / "source", uuid4().hex[:10]), tmp_path / "keep"
    )
    receipt_sql: list[str] = []

    def publisher_for(**kwargs: object) -> PostgresDatasetPublisher:
        """A publisher on real commits for the seeded principal."""
        return PostgresDatasetPublisher(
            principal=admin_principal(user_id),
            storage=valid_storage(),
            session_scope=committed_session_scope(engine),
            allow_legacy_unclassified=True,
            **kwargs,  # type: ignore[arg-type]
        )

    try:
        assert (await publisher_for().publish(validated)).status == "accepted"
        publisher = publisher_for(run_id=run_id)
        record_terminal = publisher.record_terminal

        async def watched_record_terminal(
            report: ImportReport, dataset_id: UUID | None = None
        ) -> ImportReport:
            """Collect the SQL of the receipt write alone."""
            with _watched_sql(engine) as statements:
                result = await record_terminal(report, dataset_id)
            receipt_sql.extend(statements)
            return result

        monkeypatch.setattr(publisher, "record_terminal", watched_record_terminal)
        report = await publisher.publish(validated)
    finally:
        await engine.dispose()

    assert report.status == "duplicate"
    assert any("import_attempts" in statement.lower() for statement in receipt_sql)
    assert not [s for s in receipt_sql if "lock_timeout" in s.lower()]
