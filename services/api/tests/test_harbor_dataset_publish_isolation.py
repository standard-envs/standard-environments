"""Ticket 116 M2: what escapes a publication, and what a cancelled one leaves.

Two questions the publisher's own suite cannot ask from inside the rolled-back
outer transaction, both carried forward from the Task 7 review.

The first is what a lock-timeout expiry *is*. `publish` converts
`PublicationRefused` into a report, which is right for a decision the publisher
made and wrong for a Postgres timeout: a report saying "refused" would tell an
operator the dataset was rejected when what actually happened is that somebody
else held the lock and this attempt should be retried. So the timeout is staged
for real -- a second backend holds the exact keys `_lock_publication_identities`
takes -- and the assertion is that the `OperationalError` comes out unconverted.

The second is whether production's `session_scope` really undoes a publication
cancelled between its last write and its commit. `harbor_dataset_test_support`'s
scope is a savepoint, which is the correct isolation for the rest of the suite
and cannot answer this: `db.session.session_scope` catches `Exception`, and
`CancelledError` is a `BaseException`, so the rollback that matters here is the
one `close()` performs on the way out rather than the one the `except` clause
performs. That distinction only exists on the real thing, against real rows.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from harbor_dataset_test_support import (
    BlockingVerifiedStorage,
    admin_principal,
    valid_storage,
    validated_import,
    write_unique_fixture,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db.tables import CanonicalDatasetPublication, User
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    ResolvedComponent,
    SessionScope,
    UploadedDataset,
    _lock_publication_identities,
)
from ge_api.settings import ApiSettings
from ge_core.ports.identity import Role

#: The race suite's fixtures, re-exported so pytest resolves them here too.
#: Its second physical database is exactly what the cancellation test needs --
#: somewhere a publication may really commit without any later test seeing it --
#: and a private copy of that fixture would be forty lines of duplicated
#: `CREATE DATABASE` and alembic wiring drifting from the original.
race_database = concurrency.race_database
committed_session_scope = concurrency.committed_session_scope

#: A blocked publication that never unblocks is a failed test, not a hung one.
STAGE_TIMEOUT_SECONDS = 60.0

#: Short enough that the wait is a test rather than a coffee break, long enough
#: that a loaded machine does not report a timeout the lock holder never caused.
SHORT_LOCK_TIMEOUT = "250ms"


def shortened_lock_timeout(scope: SessionScope, timeout: str) -> SessionScope:
    """The publisher's own scope, with its `SET LOCAL lock_timeout` rewritten.

    Rewritten here rather than lowered in the publisher because the production
    default is part of what is under test: a suite that could only prove the
    timeout by shrinking the real one would be proving it about a value nobody
    ships. Only the statement carrying `lock_timeout` is touched, and it only
    ever appears in the publication transaction.
    """

    @asynccontextmanager
    async def wrapped() -> AsyncIterator[AsyncSession]:
        async with scope() as session:
            execute = session.execute

            async def rewriting(statement: object, *args: object, **kwargs: object):
                if "lock_timeout" in str(statement):
                    statement = sa.text(f"SET LOCAL lock_timeout = '{timeout}'")
                return await execute(statement, *args, **kwargs)  # type: ignore[arg-type]

            session.execute = rewriting  # type: ignore[method-assign, assignment]
            yield session

    return wrapped


class ParkingPublisher(PostgresDatasetPublisher):
    """The real publisher, held open after its last write and before its commit.

    The park is *inside* `_publish_locked`, so a cancellation delivered there
    arrives with every row of the publication already flushed. Parking before
    the writes would make "no rows afterwards" a statement about a transaction
    that never wrote any.
    """

    def __init__(self, *, parked: asyncio.Event, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.parked = parked

    async def _publish_locked(
        self,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        resolved: tuple[ResolvedComponent, ...],
    ) -> None:
        await super()._publish_locked(session, validated, uploaded, resolved)
        self.parked.set()
        await asyncio.Event().wait()


@pytest.fixture
def isolation_suffix() -> str:
    """An identity no earlier run and no concurrent run has taken."""
    return uuid4().hex[:12]


@pytest.fixture
async def isolation_import(
    tmp_path: Path, isolation_suffix: str
) -> ValidatedDatasetImport:
    fixture = write_unique_fixture(tmp_path / "dataset", isolation_suffix)
    return await validated_import(fixture, tmp_path / "keep")


async def test_publication_lock_timeout_escapes_publish_unconverted(
    engine: AsyncEngine,
    isolation_import: ValidatedDatasetImport,
) -> None:
    """A held lock times out as a driver error, not as a refusal report.

    `DBAPIError` rather than `OperationalError` because that is what SQLAlchemy
    actually raises here: the asyncpg dialect wraps `LockNotAvailableError` in
    its generic DBAPI `Error`, and `OperationalError` is a subclass of the class
    asserted, so naming the narrower one would fail against correct behaviour.
    What the assertion is really about is that nothing converted it -- a
    `refused` report would tell an operator their dataset was rejected when what
    happened is that somebody else held the lock and a retry is the answer.

    Both connections are real backends on the suite's own database, which is
    safe because nothing here commits a row: the publication transaction is the
    one that fails, and the preflight before it only reads. The holder takes the
    keys through `_lock_publication_identities` itself, so the test cannot drift
    from the derivation it is meant to contend with.
    """
    storage = BlockingVerifiedStorage(block_on_call=1)
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(),
        storage=storage,
        session_scope=shortened_lock_timeout(
            committed_session_scope(engine), SHORT_LOCK_TIMEOUT
        ),
        allow_legacy_unclassified=True,
    )
    holder = async_sessionmaker(engine, expire_on_commit=False)()
    try:
        publication = asyncio.create_task(publisher.publish(isolation_import))
        async with asyncio.timeout(STAGE_TIMEOUT_SECONDS):
            # Parked in `upload`, which is after the preflight -- so the locks
            # the preflight took are already released and the holder can have
            # them. Taken before the release, so the publication transaction
            # always finds them held.
            await storage.blocked.wait()
            await _lock_publication_identities(holder, isolation_import)
            storage.release.set()
            with pytest.raises(DBAPIError) as raised:
                await publication
    finally:
        await holder.rollback()
        await holder.close()

    assert "lock timeout" in str(raised.value)
    assert "pg_advisory_xact_lock" in str(raised.value.statement)
    assert storage.unverified_objects == set()


@pytest.fixture
async def publication_engine(race_database: str) -> AsyncIterator[AsyncEngine]:
    """A connection to the evidence database that no publisher ever uses.

    The suite's own database is the wrong place for this test: production's
    `session_scope` commits, so a publication that failed to roll back would
    leave rows every later test could see. The race database exists for rows
    that commit and stay, and the assertion here is that this one leaves none.
    """
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(race_database, poolclass=sa.pool.NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def publication_admin(publication_engine: AsyncEngine) -> str:
    """A committed admin, because `tasks.contributor_id` is a foreign key.

    UUID-suffixed and never deleted, following the race suite: a row that
    commits and stays can only collide with a run that reuses its identity, and
    nothing does.
    """
    user_id = f"dev-cancel-admin-{uuid4().hex[:8]}"
    async with async_sessionmaker(publication_engine, expire_on_commit=False)() as s:
        s.add(User(user_id=user_id, role=Role.ADMIN, display_name="Cancel Admin"))
        await s.commit()
    return user_id


@pytest.fixture
async def production_session_scope(
    race_database: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SessionScope]:
    """`ge_api.db.session.session_scope` itself, bound to the evidence database.

    The engine is disposed on both sides: it is a process-wide singleton built
    from settings on first use, so leaving one pointed at this database would
    hand it to every later test that constructs a session from settings.
    """
    from ge_api.db import session as db_session

    await db_session.dispose_engine()
    settings = ApiSettings(database_url=race_database)
    monkeypatch.setattr(db_session, "get_api_settings", lambda: settings)
    try:
        yield db_session.session_scope
    finally:
        await db_session.dispose_engine()


async def test_cancelled_publication_commits_nothing_through_real_session_scope(
    production_session_scope: SessionScope,
    publication_engine: AsyncEngine,
    publication_admin: str,
    isolation_import: ValidatedDatasetImport,
) -> None:
    """Cancelled with every row written: production's scope leaves none of them.

    `CancelledError` is a `BaseException`, so it misses `session_scope`'s
    `except Exception` rollback entirely and the undo has to come from the
    session closing. This is the test that says it does.
    """
    parked = asyncio.Event()
    publisher = ParkingPublisher(
        parked=parked,
        principal=admin_principal(publication_admin),
        storage=valid_storage(),
        session_scope=production_session_scope,
        allow_legacy_unclassified=True,
    )

    publication = asyncio.create_task(publisher.publish(isolation_import))
    async with asyncio.timeout(STAGE_TIMEOUT_SECONDS):
        await parked.wait()
        publication.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publication

    dataset = isolation_import.manifest.dataset
    async with async_sessionmaker(publication_engine, expire_on_commit=False)() as s:
        committed = await s.scalar(
            sa.select(sa.func.count())
            .select_from(CanonicalDatasetPublication)
            .where(
                CanonicalDatasetPublication.name == dataset.name,
                CanonicalDatasetPublication.version == dataset.version,
            )
        )
    assert committed == 0
