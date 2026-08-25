"""Ticket 116 M2: two real connections racing for one canonical identity.

Every other publication test runs inside the suite's rolled-back outer
transaction, which is the right isolation for asking what one publisher
writes and the wrong one for asking what two do at once: a savepoint cannot
contend with itself, so a "race" staged there would prove only that the code
runs twice. These tests open **two independent engines**, commit real rows, and
never clean up.

Those rows go in a **second physical database** -- `<test database>_races`,
created and migrated once per session -- rather than in the suite's own. Not
squeamishness: rows that commit and stay are visible to every later test, and
several elsewhere in the monorepo count `tasks` and `validity_gate_results`
globally on the documented assumption that only their own fixtures wrote any.
Committing into the shared database made seven of them fail, all of them
accusing whatever ran nearest. Ordering alone does not fix that -- `test_z_`
sorts this file last within `services/api/tests`, and `services/worker/tests`
still runs after all of it -- so the isolation has to be the database, not the
alphabet. The name is kept because it is the one the ticket's file map names.

Every identity is UUID-suffixed, so a run never collides with an earlier run's
committed rows and never needs to delete them. The evidence database is
derived from the run's own test database name, so a fresh run gets a fresh
one; `dropdb`/`TRUNCATE` here would be the suite quietly erasing its own
evidence.

The barrier is the point. Both racers finish their preflight and their upload
before either is allowed to open the publication transaction, so both are
genuinely inside the window the advisory locks exist to serialise. Without it
the loser could start after the winner had already committed, which is a
sequence rather than a race and would pass against a publisher with no locking
at all.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import (
    admin_principal,
    valid_storage,
    validated_import,
    write_unique_fixture,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.tables import CanonicalDatasetPublication, CanonicalDatasetTask, User
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    ResolvedComponent,
    SessionScope,
    UploadedDataset,
)
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

RACE_ADMIN_ID = "dev-race-admin"

#: A hung race is a failed race. `asyncio.Barrier` waits forever by default, so
#: a publisher that refuses before reaching it would otherwise park the suite
#: rather than fail it.
RACE_TIMEOUT_SECONDS = 60.0

#: `insufficient_privilege`. The one Postgres failure the race database's
#: creation converts into a skip, because it is a missing grant on the
#: machine rather than anything the branch changed.
INSUFFICIENT_PRIVILEGE = "42501"

Counter = Callable[[ValidatedDatasetImport], Awaitable[int]]


def committed_session_scope(engine: AsyncEngine) -> SessionScope:
    """`db.session.session_scope`'s contract, bound to one engine.

    Commit on success, roll back on anything else. `BaseException` rather than
    `Exception` so a cancelled publication rolls back explicitly instead of
    relying on `close()` to undo it as a side effect of releasing the
    connection.
    """
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    @asynccontextmanager
    async def scope() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    return scope


class BarrieredPublisher(PostgresDatasetPublisher):
    """The real publisher, held at the door of its publication transaction.

    The barrier is placed after `upload` rather than after `precheck` because
    the upload is the long half: releasing both racers before it would let one
    finish uploading, publish, and commit while the other was still writing
    bytes, and the contention under test would never happen.
    """

    def __init__(
        self,
        *,
        barrier: asyncio.Barrier,
        principal: Principal,
        storage: ObjectStorage,
        session_scope: SessionScope,
    ) -> None:
        super().__init__(
            principal=principal, storage=storage, session_scope=session_scope
        )
        self._barrier = barrier

    async def upload(
        self,
        validated: ValidatedDatasetImport,
        resolved: tuple[ResolvedComponent, ...],
    ) -> UploadedDataset:
        uploaded = await super().upload(validated, resolved)
        await self._barrier.wait()
        return uploaded


@pytest.fixture(scope="session")
def race_database(migrated_database: str) -> str:
    """A second migrated database, for rows that commit and are meant to stay.

    Created rather than reused, and never dropped. Derived from the run's own
    test database name so a fresh run gets a fresh one and a repeated run
    against the same database keeps appending -- which is harmless, because
    every identity here carries a UUID nothing else will ever claim.

    `CREATE DATABASE` cannot run inside a transaction, hence the autocommit
    connection to `postgres`; the migration itself runs the real alembic
    scripts, so this database is the schema at head rather than a hand-built
    approximation of it.

    The target is passed as `-x url=`, not as `sqlalchemy.url`. `migrations/
    env.py` overwrites that option from `get_api_settings().database_url` and
    documents `-x url=` as the one-off override, so setting the option alone
    migrates the *suite's* database and leaves this one empty -- which then
    surfaces as `relation "users" does not exist` from the first insert.

    **Postgres preconditions.** The test role needs `CONNECT` on the
    maintenance database `postgres` and the `CREATEDB` privilege, neither of
    which the rest of the suite requires -- everything else runs inside a
    database somebody already created. CI never runs this file (it runs
    `make contracts lint` only), so the first person to meet the requirement
    is on a fresh machine at pre-push, and a raw `InsufficientPrivilege` there
    reads like a broken test rather than a missing grant. Hence the skip
    below, which is deliberately narrow: only SQLSTATE 42501 becomes a skip,
    and every other failure still raises.
    """
    from alembic import command
    from alembic.config import Config

    from ge_api.testing import API_ROOT

    sync = sa.engine.make_url(migrated_database.replace("+asyncpg", "+psycopg"))
    assert sync.database is not None
    race = sync.set(database=f"{sync.database}_races")
    admin = sa.create_engine(
        sync.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    try:
        with admin.connect() as connection:
            present = connection.scalar(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": race.database},
            )
            if not present:
                connection.execute(sa.text(f'CREATE DATABASE "{race.database}"'))
    except sa.exc.DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != INSUFFICIENT_PRIVILEGE:
            raise
        pytest.skip(
            "the race suite needs CONNECT on the `postgres` database and the "
            f"CREATEDB privilege to create `{race.database}`; grant them with "
            "`ALTER ROLE <role> CREATEDB` and re-run"
        )
    finally:
        admin.dispose()
    url = race.set(drivername="postgresql+asyncpg").render_as_string(
        hide_password=False
    )
    config = Config(
        str(API_ROOT / "alembic.ini"), cmd_opts=SimpleNamespace(x=[f"url={url}"])
    )
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    command.upgrade(config, "head")
    return url


@pytest.fixture
async def race_engines(
    race_database: str,
) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    """Two engines, so the two publishers hold two real Postgres backends.

    `NullPool` so each session opens its own connection: a pooled pair could
    hand both publishers the same connection and turn the race into two
    statements on one backend, which cannot contend and cannot deadlock.
    """
    engines = tuple(
        create_async_engine(race_database, poolclass=sa.pool.NullPool) for _ in range(2)
    )
    try:
        yield engines[0], engines[1]
    finally:
        for engine in engines:
            await engine.dispose()


@pytest.fixture
async def race_admin(race_engines: tuple[AsyncEngine, AsyncEngine]) -> str:
    """One committed admin, inserted idempotently.

    The suite's `users` fixture writes inside the rolled-back outer
    transaction, so nothing it creates is visible to these connections. This
    row has to survive the test that made it, because `tasks.contributor_id`
    references it and those task rows are the committed evidence.
    """
    factory = async_sessionmaker(race_engines[0], expire_on_commit=False)
    async with factory() as session:
        await session.execute(
            pg_insert(User.__table__)
            .values(
                user_id=RACE_ADMIN_ID,
                role=Role.ADMIN,
                display_name="Race Admin",
            )
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        await session.commit()
    return RACE_ADMIN_ID


@pytest.fixture
def race_storage() -> ObjectStorage:
    """One CAS shared by both racers.

    Shared on purpose: the writes are content-addressed, so two publishers
    uploading the same dataset land the same bytes at the same addresses, and
    a store that could not take that concurrently would be the bug.
    """
    return valid_storage()


@pytest.fixture
async def concurrent_publishers(
    race_engines: tuple[AsyncEngine, AsyncEngine],
    race_admin: str,
    race_storage: ObjectStorage,
) -> tuple[BarrieredPublisher, BarrieredPublisher]:
    barrier = asyncio.Barrier(2)

    def build(engine: AsyncEngine) -> BarrieredPublisher:
        return BarrieredPublisher(
            barrier=barrier,
            principal=admin_principal(race_admin),
            storage=race_storage,
            session_scope=committed_session_scope(engine),
        )

    return build(race_engines[0]), build(race_engines[1])


@pytest.fixture
def race_suffix() -> str:
    """The identity nobody else owns, in this database or any other run."""
    return uuid4().hex[:12]


@pytest.fixture
async def canonical_import(tmp_path: Path, race_suffix: str) -> ValidatedDatasetImport:
    fixture = write_unique_fixture(tmp_path / "dataset", race_suffix)
    return await validated_import(fixture, tmp_path / "keep")


@pytest.fixture
async def conflicting_imports(
    tmp_path: Path, race_suffix: str
) -> tuple[ValidatedDatasetImport, ValidatedDatasetImport]:
    """Two conversions claiming one canonical identity with different bytes.

    Same name, version, and source revision; a different description, so a
    different manifest digest. That is the collision `uq_canonical_dataset_
    identity` names and the one a classifier reading only `manifest_digest`
    equality would mistake for a duplicate.
    """
    first = write_unique_fixture(tmp_path / "first", race_suffix)
    second = write_unique_fixture(
        tmp_path / "second",
        race_suffix,
        description="A second conversion of the same upstream revision.",
    )
    assert first.manifest_digest != second.manifest_digest
    return (
        await validated_import(first, tmp_path / "keep-first"),
        await validated_import(second, tmp_path / "keep-second"),
    )


def _identity(validated: ValidatedDatasetImport) -> tuple[str, str, str, str]:
    dataset = validated.manifest.dataset
    return (
        dataset.name,
        dataset.version,
        dataset.source_revision.kind,
        dataset.source_revision.value,
    )


@pytest.fixture
def committed_identity_count(
    race_engines: tuple[AsyncEngine, AsyncEngine],
) -> Counter:
    """Publications visible on a connection neither racer ever used.

    A count read through one of the racers' own sessions would see that
    session's uncommitted work; this one can only ever see what actually
    committed.
    """
    factory = async_sessionmaker(race_engines[0], expire_on_commit=False)

    async def count(validated: ValidatedDatasetImport) -> int:
        name, version, revision_kind, revision_value = _identity(validated)
        async with factory() as session:
            return (
                await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(CanonicalDatasetPublication)
                    .where(
                        CanonicalDatasetPublication.name == name,
                        CanonicalDatasetPublication.version == version,
                        CanonicalDatasetPublication.source_revision_kind
                        == revision_kind,
                        CanonicalDatasetPublication.source_revision_value
                        == revision_value,
                    )
                )
            ) or 0

    return count


@pytest.fixture
def committed_membership_count(
    race_engines: tuple[AsyncEngine, AsyncEngine],
) -> Counter:
    factory = async_sessionmaker(race_engines[0], expire_on_commit=False)

    async def count(validated: ValidatedDatasetImport) -> int:
        name, version, revision_kind, revision_value = _identity(validated)
        async with factory() as session:
            return (
                await session.scalar(
                    sa.select(sa.func.count())
                    .select_from(CanonicalDatasetTask)
                    .join(
                        CanonicalDatasetPublication,
                        CanonicalDatasetPublication.dataset_id
                        == CanonicalDatasetTask.dataset_id,
                    )
                    .where(
                        CanonicalDatasetPublication.name == name,
                        CanonicalDatasetPublication.version == version,
                        CanonicalDatasetPublication.source_revision_kind
                        == revision_kind,
                        CanonicalDatasetPublication.source_revision_value
                        == revision_value,
                    )
                )
            ) or 0

    return count


async def test_concurrent_identical_imports_converge_to_accepted_and_duplicate(
    concurrent_publishers: tuple[BarrieredPublisher, BarrieredPublisher],
    canonical_import: ValidatedDatasetImport,
    committed_identity_count: Counter,
    committed_membership_count: Counter,
) -> None:
    """Two backends, one dataset: exactly one publication, no second attempt.

    The loser must report `duplicate`, not `accepted` and not a unique-key
    error. Its preflight said the identity was free -- that answer was taken
    under locks that ended with its own transaction -- and the publication
    transaction's second classification is the one that decides.
    """
    async with asyncio.timeout(RACE_TIMEOUT_SECONDS):
        reports = await asyncio.gather(
            concurrent_publishers[0].publish(canonical_import),
            concurrent_publishers[1].publish(canonical_import),
        )

    assert sorted(report.status for report in reports) == ["accepted", "duplicate"]
    assert all(report.diagnostics == () for report in reports)
    assert await committed_identity_count(canonical_import) == 1
    assert await committed_membership_count(canonical_import) == len(
        canonical_import.tasks
    )


async def test_concurrent_conflicting_imports_converge_to_accept_and_identity_conflict(
    concurrent_publishers: tuple[BarrieredPublisher, BarrieredPublisher],
    conflicting_imports: tuple[ValidatedDatasetImport, ValidatedDatasetImport],
    committed_identity_count: Counter,
    committed_membership_count: Counter,
) -> None:
    """Same identity, different bytes: one publishes, one is refused.

    Not a duplicate -- the second conversion's manifest digest differs, so
    admitting it would leave the identity pointing at bytes it does not
    describe -- and not an `IntegrityError` surfacing from the unique index
    after a full upload, which is the same answer with none of the
    attribution.
    """
    async with asyncio.timeout(RACE_TIMEOUT_SECONDS):
        reports = await asyncio.gather(
            concurrent_publishers[0].publish(conflicting_imports[0]),
            concurrent_publishers[1].publish(conflicting_imports[1]),
        )

    assert sorted(report.status for report in reports) == ["accepted", "refused"]
    refused = next(report for report in reports if report.status == "refused")
    assert [item.code for item in refused.diagnostics] == ["identity_conflict"]
    assert await committed_identity_count(conflicting_imports[0]) == 1
    assert await committed_membership_count(conflicting_imports[0]) == len(
        conflicting_imports[0].tasks
    )
