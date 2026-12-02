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

**One slug in this database is spoken for, permanently.** `race_catalog`
commits an approved `catalog_apps` row for `secret-app` and nothing here ever
deletes it, so from the first run onward this database is one in which the
shared catalog *owns* that slug. `catalog_apps.slug` is globally unique, which
makes that state both unavoidable and irreversible for the file: a later test
wanting `secret-app` to be unknown to the catalog cannot get it by seeding
differently, ordering itself earlier, or asking for a fresh fixture -- the row
is already committed by the time it runs.

So: **any future test here that needs a slug the catalog does not own must
use a different slug**, and say which one and why. `private-app` is the
already-unknown half of the two-app fixture and stays that way by the same
rule -- nothing in this file may ever seed it into `catalog_apps`, because
every private-registration proof below depends on the catalog not owning it.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol
from uuid import uuid4

import pytest
import sqlalchemy as sa
from harbor_dataset_test_support import (
    COMPONENT_SLUG,
    PRIVATE_SLUG,
    admin_principal,
    create_second_database,
    insert_reviewed_component,
    valid_storage,
    validated_import,
    write_private_app_fixture,
    write_renamed_private_app_fixture,
    write_unique_fixture,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    CatalogApp,
    DatasetPrivateApp,
    User,
)
from ge_api.services.harbor_dataset_import import ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    PublicationPrecheck,
    SessionScope,
    UploadedDataset,
)
from ge_core.models.catalog import SecurityReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.storage import ObjectStorage

RACE_ADMIN_ID = "dev-race-admin"

#: A hung race is a failed race. `asyncio.Barrier` waits forever by default, so
#: a publisher that refuses before reaching it would otherwise park the suite
#: rather than fail it.
RACE_TIMEOUT_SECONDS = 60.0

Counter = Callable[[ValidatedDatasetImport], Awaitable[int]]


class PrivateCounter(Protocol):
    """What a test names when it wants private app rows counted.

    A protocol rather than a `Callable` alias because the count is scoped by
    keyword and `Callable` cannot express keyword-only parameters -- the
    alias would have had to be `Callable[..., ...]`, which types the one
    thing a caller can get wrong as `Any`.
    """

    async def __call__(
        self, *, manifest_digests: tuple[str, ...], slug: str | None = None
    ) -> int: ...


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
            principal=principal,
            storage=storage,
            session_scope=session_scope,
            allow_legacy_unclassified=True,
        )
        self._barrier = barrier

    async def upload(
        self,
        validated: ValidatedDatasetImport,
        precheck: PublicationPrecheck,
    ) -> UploadedDataset:
        uploaded = await super().upload(validated, precheck)
        await self._barrier.wait()
        return uploaded


@pytest.fixture(scope="session")
def race_database(migrated_database: str) -> str:
    """A second migrated database, for rows that commit and are meant to stay.

    Created rather than reused, and never dropped. Derived from the run's own
    test database name so a fresh run gets a fresh one and a repeated run
    against the same database keeps appending -- which is harmless, because
    every identity here carries a UUID nothing else will ever claim.

    The mechanics -- creating it out of transaction, migrating it with the
    real alembic scripts, and converting only SQLSTATE 42501 into a skip --
    are `create_second_database`'s, shared with the durability suite in
    `harbor_dataset_test_support`. They were duplicated in both files until
    M3 task 8, which meant a fix to one of the two copies was a fix to
    neither.
    """
    return create_second_database(
        migrated_database, suffix="races", purpose="the race suite"
    )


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


@pytest.fixture
async def race_catalog(
    race_engines: tuple[AsyncEngine, AsyncEngine], race_admin: str
) -> None:
    """The one approved app the two-app fixture's reviewed half needs.

    Committed, and inserted only when this database does not already own the
    slug: `catalog_apps.slug` is globally unique, so a second insert would
    fail rather than be ignored, and a re-run against the same race database
    has to find the catalog state it needs instead of colliding with it.

    Without it `secret-app` is a slug the catalog does not own and the
    publisher plans *both* apps privately -- which would still be accepted,
    and would silently turn every `private_app_total == 1` assertion below
    into a claim about a dataset with two private apps.

    **This permanently claims `secret-app` in the race database.** Nothing
    here deletes it and `catalog_apps.slug` is globally unique, so a future
    test in this file that needs a catalog-unknown app must pick a *different*
    slug -- there is no ordering or fixture arrangement that gets this one
    back. See the module docstring.
    """
    workdir = Path(tempfile.mkdtemp(prefix="ge-p116-race-catalog-"))
    try:
        fixture = write_renamed_private_app_fixture(workdir / "dataset", "catalog")
        validated = await validated_import(fixture, workdir / "keep")
        reviewed = next(
            item.record
            for item in validated.components
            if item.record.slug == COMPONENT_SLUG
        )
        factory = async_sessionmaker(race_engines[0], expire_on_commit=False)
        async with factory() as session:
            owned = await session.scalar(
                sa.select(CatalogApp.app_id).where(CatalogApp.slug == COMPONENT_SLUG)
            )
            if owned is None:
                await insert_reviewed_component(
                    session,
                    race_admin,
                    reviewed,
                    app_state=SecurityReviewState.APPROVED,
                    component_state=SecurityReviewState.APPROVED,
                )
            await session.commit()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


@pytest.fixture
async def canonical_private_app_import(
    tmp_path: Path, race_suffix: str, race_catalog: None
) -> ValidatedDatasetImport:
    """The two-app dataset, at an identity no earlier run committed.

    Shadows the support module's fixture of the same name on purpose. That
    one publishes at the checked-in `fixture/ticket116-minimal` identity,
    which is exactly right inside the suite's rolled-back transaction and
    exactly wrong here: these rows commit and stay, so a second run against
    the same race database would meet its own predecessor and be refused for
    `identity_conflict` instead of racing.
    """
    fixture = write_renamed_private_app_fixture(tmp_path / "private", race_suffix)
    return await validated_import(fixture, tmp_path / "keep-private")


@pytest.fixture
async def disjoint_private_imports(
    tmp_path: Path, race_catalog: None
) -> tuple[ValidatedDatasetImport, ValidatedDatasetImport]:
    """Two unrelated datasets that each declare the same private app.

    Different dataset names and different task identities, so the only keys
    they share are the two `ge:component:` locks -- which is the whole point.
    116-D5 says a private slug may be registered by any number of datasets
    because it is not in the shared catalog at all, and that claim is about
    what two connections do at the same moment, so it is settled by a race
    rather than by two sequential publications on one session.
    """
    first = write_renamed_private_app_fixture(
        tmp_path / "disjoint-first", uuid4().hex[:12]
    )
    second = write_renamed_private_app_fixture(
        tmp_path / "disjoint-second", uuid4().hex[:12]
    )
    assert first.manifest_digest != second.manifest_digest
    return (
        await validated_import(first, tmp_path / "keep-disjoint-first"),
        await validated_import(second, tmp_path / "keep-disjoint-second"),
    )


@pytest.fixture
async def conflicting_private_imports(
    tmp_path: Path, race_suffix: str, race_catalog: None
) -> tuple[ValidatedDatasetImport, ValidatedDatasetImport]:
    """Two conversions of one two-app dataset, differing only in description.

    The same collision `conflicting_imports` stages, with a private app in
    the set: same four-part identity, different manifest bytes. A classifier
    that mistook it for a duplicate would leave the identity pointing at
    bytes it does not describe, and one that let both through would leave two
    private aggregates under one identity.
    """
    first = write_unique_fixture(
        tmp_path / "conflict-first",
        race_suffix,
        base=write_private_app_fixture,
    )
    second = write_unique_fixture(
        tmp_path / "conflict-second",
        race_suffix,
        description="A second conversion of the same two-app revision.",
        base=write_private_app_fixture,
    )
    assert first.manifest_digest != second.manifest_digest
    return (
        await validated_import(first, tmp_path / "keep-conflict-first"),
        await validated_import(second, tmp_path / "keep-conflict-second"),
    )


@pytest.fixture
def committed_private_app_count(
    race_engines: tuple[AsyncEngine, AsyncEngine],
) -> PrivateCounter:
    """Private app rows visible on a session neither racer ever used.

    The engine is shared with the first racer; the session and its connection
    are not. `race_engines` uses `NullPool`, so every session opens its own
    backend and this count can only ever see committed rows.

    Scoped by the manifest digests of the publications under test rather than
    counted over the whole table: this database is never dropped and a
    repeated run appends, so a whole-table census of one slug would report
    the sum of every run that ever raced here.
    """
    factory = async_sessionmaker(race_engines[0], expire_on_commit=False)

    async def count(
        *, manifest_digests: tuple[str, ...], slug: str | None = None
    ) -> int:
        statement = (
            sa.select(sa.func.count())
            .select_from(DatasetPrivateApp)
            .join(
                CanonicalDatasetPublication,
                CanonicalDatasetPublication.dataset_id == DatasetPrivateApp.dataset_id,
            )
            .where(CanonicalDatasetPublication.manifest_digest.in_(manifest_digests))
        )
        if slug is not None:
            statement = statement.where(DatasetPrivateApp.app_slug == slug)
        async with factory() as session:
            return (await session.scalar(statement)) or 0

    return count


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
    """Publications visible on a session neither racer ever used.

    A count read through one of the racers' own sessions would see that
    session's uncommitted work; this one can only ever see what actually
    committed. It shares an *engine* with the first racer, which is safe
    because `race_engines` uses `NullPool`: every session opens its own
    backend connection, so nothing is inherited from the racer that engine
    also serves.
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










