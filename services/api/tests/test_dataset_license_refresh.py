"""The licence refresh: a publication's licence columns follow its bundle README,
with no pipeline run, no classification and no other row touched."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
import test_z_harbor_dataset_concurrency as concurrency
from harbor_dataset_test_support import (
    PublisherFactory,
    admin_principal,
    valid_storage,
    validated_import,
    write_unique_fixture,
)
from harbor_dataset_test_support import canonical_fixture as canonical_fixture
from harbor_dataset_test_support import canonical_import as canonical_import
from harbor_dataset_test_support import publisher_factory as publisher_factory
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_harbor_dataset_license_update import _published_row, _revise_manifest

from ge_api import cli
from ge_api.db.base import Base
from ge_api.db.tables import CanonicalDatasetPublication, User
from ge_api.db.tables.dataset_pipelines import DatasetPipelineDefinition
from ge_api.services import dataset_license_refresh
from ge_api.services.dataset_license_refresh import (
    LicenseRefreshRow,
    refresh_licenses,
)
from ge_api.services.harbor_dataset_import import ImportLimits, ValidatedDatasetImport
from ge_api.services.harbor_dataset_publish import (
    PostgresDatasetPublisher,
    lock_publication_identity,
)
from ge_core.ports.identity import Role
from ge_core.ports.storage import ObjectStorage

_LICENSE_COLUMNS = {"license_expression", "license_source"}
_BUNDLE = "fixture-bundle"

#: The race suite's second database and its two real backends, re-exported so
#: pytest resolves them here: rows that commit there never reach another test.
race_database = concurrency.race_database
race_engines = concurrency.race_engines
race_admin = concurrency.race_admin
_MIT_SOURCE = (
    "urn:ge:harbor-dataset-license:fixture/ticket116-minimal:"
    "readme.heading.license:README.md"
)


async def _snapshot(session: AsyncSession) -> dict[str, list[str]]:
    """Every row of every table as JSON text, minus the two licence columns."""
    await session.flush()
    snapshot: dict[str, list[str]] = {}
    for table in Base.metadata.tables.values():
        row = "to_jsonb(t)"
        if table.name == CanonicalDatasetPublication.__tablename__:
            row += "".join(f" - '{column}'" for column in sorted(_LICENSE_COLUMNS))
        rows = await session.scalars(
            sa.text(f'SELECT ({row})::text FROM "{table.name}" t ORDER BY 1')
        )
        snapshot[table.name] = list(rows)
    return snapshot


async def _licenses(session: AsyncSession) -> list[tuple[str, str, str | None]]:
    """(version, license_expression, license_source) for every publication."""
    rows = await session.execute(
        sa.select(
            CanonicalDatasetPublication.version,
            CanonicalDatasetPublication.license_expression,
            CanonicalDatasetPublication.license_source,
        ).order_by(CanonicalDatasetPublication.version)
    )
    return [tuple(row) for row in rows]


async def _bundle(
    session: AsyncSession,
    tmp_path: Path,
    name: str,
    readme: str | None,
    bundle: str = _BUNDLE,
) -> Path:
    """Register one bundle for `name` under a catalog root and write its README."""
    catalog_root = tmp_path / "catalog"
    (catalog_root / bundle / "tasks").mkdir(parents=True, exist_ok=True)
    if readme is not None:
        (catalog_root / bundle / "README.md").write_text(readme)
    session.add(
        DatasetPipelineDefinition(
            definition_id=uuid4(),
            catalog_dataset_id=name,
            dataset_root=bundle,
            tasks_path=f"{bundle}/tasks",
            manifest_path=f"{bundle}/tasks/dataset.toml",
            task_index_path=f"{bundle}/task-index.json",
            source_id="example/source",
            source_revision="r1",
            family="example",
            readiness="runnable",
            task_count=1,
            adapter_name="catalog-adoption",
            adapter_version="1",
            mapping_digest="sha256:" + "a" * 64,
            catalog_digest="sha256:" + "b" * 64,
            blocked_reasons=[],
        )
    )
    await session.flush()
    return catalog_root


async def _published(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    readme: str | None = "# Bundle\n\n- License: MIT (upstream `LICENSE`)\n",
    storage: ObjectStorage | None = None,
) -> Path:
    """Publish the UNKNOWN fixture and register its bundle; returns the catalog."""
    report = await publisher_factory(storage or valid_storage()).publish(
        canonical_import
    )
    assert report.status == "accepted"
    return await _bundle(
        session, tmp_path, canonical_import.manifest.dataset.name, readme
    )


async def test_apply_updates_only_the_license_columns(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Every other column of every table is byte-identical before and after."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    before = await _snapshot(session)
    assert before["canonical_dataset_tasks"]

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [(row.action, row.current, row.found) for row in rows] == [
        ("update", "UNKNOWN", "MIT")
    ]
    assert rows[0].evidence[0][0] == f"{_BUNDLE}/README.md"
    assert await _snapshot(session) == before
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_dry_run_writes_nothing(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Without `apply` the report names the update and no row changes."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    before = await _snapshot(session)

    rows = await refresh_licenses(session, catalog_root)

    assert [(row.action, row.found, row.source) for row in rows] == [
        ("update", "MIT", _MIT_SOURCE)
    ]
    assert await _snapshot(session) == before
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]


async def test_unknown_never_overwrites_a_known_license(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """A README that lost its licence line leaves the stored licence in place."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    await refresh_licenses(session, catalog_root, apply=True)
    (catalog_root / _BUNDLE / "README.md").write_text("# Bundle\n\nNo licence here.\n")

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [(row.action, row.current, row.found) for row in rows] == [
        ("kept", "MIT", "UNKNOWN")
    ]
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_a_different_known_license_is_refused_not_written(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """A relicensing is reported, not written; the refresh only fills UNKNOWN."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    await refresh_licenses(session, catalog_root, apply=True)
    (catalog_root / _BUNDLE / "README.md").write_text("- License: Apache-2.0\n")

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [(row.action, row.current, row.found) for row in rows] == [
        ("relicense_refused", "MIT", "Apache-2.0")
    ]
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_a_bundle_whose_manifest_drifted_still_refreshes(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Only the README is read, so a drifted `dataset.toml` does not block it."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    (catalog_root / _BUNDLE / "tasks" / "dataset.toml").write_text(
        '[dataset]\nname = "fixture/ticket116-minimal"\nversion = "9.9.9"\n'
    )

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [row.action for row in rows] == ["update"]
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_every_published_version_takes_the_bundle_license(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """One licence per benchmark: an older version is filled from the same README."""
    publisher = publisher_factory(valid_storage())
    assert (await publisher.publish(canonical_import)).status == "accepted"
    newer = _revise_manifest(canonical_import, dataset_update={"version": "1.0.1"})
    assert (await publisher.publish(newer)).status == "accepted"
    catalog_root = await _bundle(
        session, tmp_path, canonical_import.manifest.dataset.name, "License: MIT\n"
    )

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [(row.version, row.action) for row in rows] == [
        ("1.0.0", "update"),
        ("1.0.1", "update"),
    ]
    assert await _licenses(session) == [
        ("1.0.0", "MIT", _MIT_SOURCE),
        ("1.0.1", "MIT", _MIT_SOURCE),
    ]


@pytest.mark.parametrize(
    ("readme", "registered", "action"),
    [
        ("# Bundle\n\nMIT-licensed upstream.\n", True, "not_found"),
        (None, True, "not_found"),
        ("- License: MIT\n", False, "unregistered"),
    ],
)
async def test_a_publication_without_a_readable_license_is_reported_untouched(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    readme: str | None,
    registered: bool,
    action: str,
) -> None:
    """Prose, a missing README and an unregistered bundle all leave UNKNOWN alone."""
    name = canonical_import.manifest.dataset.name if registered else "other/bundle"
    assert (
        await publisher_factory(valid_storage()).publish(canonical_import)
    ).status == "accepted"
    catalog_root = await _bundle(session, tmp_path, name, readme)

    rows = await refresh_licenses(session, catalog_root, apply=True)

    assert [(row.action, row.found) for row in rows] == [(action, "UNKNOWN")]
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]


async def test_a_pipeline_rerun_after_a_refresh_is_a_duplicate_not_a_conflict(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """The refresh writes the source curation would, so a later run of the same
    version meets its own licence and changes nothing."""
    storage = valid_storage()
    catalog_root = await _published(
        publisher_factory,
        canonical_import,
        session,
        tmp_path,
        "## License: MIT\n",
        storage,
    )
    await refresh_licenses(session, catalog_root, apply=True)
    row = await _published_row(
        session,
        (
            canonical_import.manifest.dataset.name,
            canonical_import.manifest.dataset.version,
            canonical_import.manifest.dataset.source_revision.kind,
            canonical_import.manifest.dataset.source_revision.value,
        ),
    )
    recurated = _revise_manifest(
        canonical_import,
        provenance_update={
            "license_expression": row.license_expression,
            "license_source": row.license_source,
        },
    )

    report = await publisher_factory(storage).publish(recurated)

    assert report.status == "duplicate"
    assert row.license_source == _MIT_SOURCE


async def test_a_rerun_that_curates_unknown_after_a_refresh_is_still_a_duplicate(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """A receipt that pins no README makes curation emit UNKNOWN again; that manifest
    is the stored one byte for byte, so the run is a duplicate and the licence stays."""
    storage = valid_storage()
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path, storage=storage
    )
    await refresh_licenses(session, catalog_root, apply=True)

    report = await publisher_factory(storage).publish(canonical_import)

    assert report.status == "duplicate"
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_a_bundle_over_the_license_evidence_byte_limit_is_unreadable(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """All candidates share one `max_license_evidence_bytes`, as at admission."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    (catalog_root / _BUNDLE / "LICENSE").write_text("x" * 4096)

    rows = await refresh_licenses(
        session,
        catalog_root,
        apply=True,
        limits=ImportLimits(max_license_evidence_bytes=1024),
    )

    assert [row.action for row in rows] == ["unreadable"]
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]


def _cli_over(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> list[str]:
    """Run the command over the test session; refuse a classifier or network call."""
    statements: list[str] = []

    @asynccontextmanager
    async def test_session_scope() -> AsyncIterator[AsyncSession]:
        """Hand the command the suite's own rolled-back session."""
        yield session

    def forbidden(*args: object, **kwargs: object) -> Any:
        """Fail the test the moment a classifier is built or a request is sent."""
        raise AssertionError("the licence refresh reached a classifier or the network")

    execute = session.execute

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        """Record each statement's text, then run it unchanged."""
        statements.append(str(statement))
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(cli, "session_scope", test_session_scope)
    monkeypatch.setattr(session, "execute", recording_execute)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(
        "ge_core.adapters.openrouter_taxonomy.OpenRouterJevTaxonomyClassifier.__init__",
        forbidden,
    )
    monkeypatch.setattr(
        "ge_orchestrator.taxonomy_classification.build_report", forbidden
    )
    return statements


async def test_command_applies_with_no_classification_and_no_network_call(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--apply` writes the licence; a classifier or HTTP call would fail the test."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    statements = _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--apply", "--catalog", str(catalog_root)]
    )

    assert await cli._run_dataset_license_refresh(args) == 0

    out = capsys.readouterr().out
    assert "update\tfixture/ticket116-minimal@1.0.0\tUNKNOWN -> MIT" in out
    assert "README.md@sha256:" in out
    assert "written=1" in out
    assert "SET TRANSACTION READ ONLY" not in statements
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_command_is_a_read_only_dry_run_by_default(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The default run reports, writes nothing, and makes its transaction read-only
    so that Postgres itself refuses a write."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    before = await _snapshot(session)
    statements = _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--catalog", str(catalog_root)]
    )
    assert args.apply is False

    assert await cli._run_dataset_license_refresh(args) == 0

    out = capsys.readouterr().out
    assert "update\tfixture/ticket116-minimal@1.0.0\tUNKNOWN -> MIT" in out
    assert "written=0 (dry run; pass --apply)" in out
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert await _snapshot(session) == before
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]
    with pytest.raises(DBAPIError, match="read-only transaction"):
        await session.execute(
            sa.update(CanonicalDatasetPublication).values(license_expression="MIT")
        )


async def test_command_names_a_requested_dataset_that_has_no_publication(
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A typo in --dataset is an error, not a silent empty report."""
    _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--dataset", "no/such", "--catalog", str(tmp_path)]
    )

    assert await cli._run_dataset_license_refresh(args) == 3

    assert "no publication named: no/such" in capsys.readouterr().err


async def test_command_refuses_a_non_admin_before_the_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The licence columns are the operator's to write, like every pipeline command."""

    def forbidden(*args: object, **kwargs: object) -> object:
        """Fail the test if the refused command opens a session."""
        raise AssertionError("unauthorized command reached the database")

    monkeypatch.setattr(cli, "session_scope", forbidden)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--apply", "--as-user", "dev-contributor"]
    )

    assert await cli._run_dataset_license_refresh(args) == 2


async def test_command_refuses_an_admin_whose_stored_role_was_revoked(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored role decides, as on the publication path: a demoted row is refused."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    await session.execute(
        sa.update(User).where(User.user_id == "dev-admin").values(role=Role.CONTRIBUTOR)
    )
    _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--apply", "--catalog", str(catalog_root)]
    )

    assert await cli._run_dataset_license_refresh(args) == 2
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]


async def test_command_accepts_a_stored_dev_operator(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator boundary is `is_admin`: the owner, or a dev the owner let in."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    await session.execute(
        sa.update(User).where(User.user_id == "dev-admin").values(role=Role.DEV)
    )
    _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        ["dataset-license-refresh", "--apply", "--catalog", str(catalog_root)]
    )

    assert await cli._run_dataset_license_refresh(args) == 0
    assert await _licenses(session) == [("1.0.0", "MIT", _MIT_SOURCE)]


async def test_command_writes_nothing_when_a_requested_dataset_is_unknown(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One mistyped --dataset stops the whole apply, the valid name included."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    _cli_over(monkeypatch, session)
    args = cli.build_parser().parse_args(
        [
            "dataset-license-refresh",
            "--apply",
            "--dataset",
            "fixture/ticket116-minimal",
            "--dataset",
            "no/such",
            "--catalog",
            str(catalog_root),
        ]
    )

    assert await cli._run_dataset_license_refresh(args) == 3

    assert "no publication named: no/such" in capsys.readouterr().err
    assert await _licenses(session) == [("1.0.0", "UNKNOWN", None)]


async def _publication_reads(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    catalog_root: Path,
    *,
    apply: bool,
    before_lock: str | None = None,
) -> tuple[list[str], list[LicenseRefreshRow]]:
    """Run one refresh and return the publication reads it issued, with its report.
    `before_lock` is SQL another writer commits just before the rows are locked."""
    reads: list[str] = []
    scalars = session.scalars

    async def recording_scalars(statement: Any, *args: Any, **kwargs: Any) -> Any:
        """Record each read's SQL, then run it unchanged."""
        sql = str(statement)
        if "FOR UPDATE" in sql and before_lock is not None:
            await session.execute(sa.text(before_lock))
        reads.append(sql)
        return await scalars(statement, *args, **kwargs)

    monkeypatch.setattr(session, "scalars", recording_scalars)
    rows = await refresh_licenses(session, catalog_root, apply=apply)
    monkeypatch.setattr(session, "scalars", scalars)
    return [sql for sql in reads if "canonical_dataset_publications" in sql], rows


async def test_apply_locks_only_the_rows_it_will_write(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bundles are read with no lock held; only a row about to change is locked, so
    a publish on any other row never waits on the refresh. A dry run locks nothing."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )

    dry_run, _ = await _publication_reads(
        session, monkeypatch, catalog_root, apply=False
    )
    applied, _ = await _publication_reads(
        session, monkeypatch, catalog_root, apply=True
    )
    settled, rows = await _publication_reads(
        session, monkeypatch, catalog_root, apply=True
    )

    assert dry_run and not any("FOR UPDATE" in sql for sql in dry_run)
    assert "FOR UPDATE" not in applied[0]
    assert ["FOR UPDATE" in sql for sql in applied[1:]] == [True]
    assert [row.action for row in rows] == ["unchanged"]
    assert settled and not any("FOR UPDATE" in sql for sql in settled)


async def test_apply_judges_the_locked_row_not_the_earlier_read(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is re-read under the lock: a licence that changed since the first
    read is the one judged, and it is kept. One transaction; the race is below."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )

    _, rows = await _publication_reads(
        session,
        monkeypatch,
        catalog_root,
        apply=True,
        before_lock=(
            "UPDATE canonical_dataset_publications SET"
            " license_expression = 'Apache-2.0', license_source = 'urn:other:writer'"
        ),
    )

    assert [(row.action, row.current) for row in rows] == [
        ("relicense_refused", "Apache-2.0")
    ]
    assert await _licenses(session) == [("1.0.0", "Apache-2.0", "urn:other:writer")]


async def test_apply_takes_the_publishers_identity_lock_before_it_locks_a_row(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The publisher classifies under its advisory identity lock with a plain read,
    so the refresh takes that same lock first; a dry run takes none."""
    catalog_root = await _published(
        publisher_factory, canonical_import, session, tmp_path
    )
    dataset = canonical_import.manifest.dataset
    revision = dataset.source_revision
    identity = (
        f"ge:dataset:{dataset.name}:{dataset.version}:{revision.kind}:{revision.value}"
    )
    log: list[str] = []
    execute, scalars = session.execute, session.scalars

    async def recording_execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        """Record an advisory lock by the identity it names, then run it."""
        if "pg_advisory_xact_lock" in str(statement):
            log.append(f"advisory {args[0]['identity']}")
        return await execute(statement, *args, **kwargs)

    async def recording_scalars(statement: Any, *args: Any, **kwargs: Any) -> Any:
        """Record a row lock, then run the read unchanged."""
        if "FOR UPDATE" in str(statement):
            log.append("row lock")
        return await scalars(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", recording_execute)
    monkeypatch.setattr(session, "scalars", recording_scalars)

    await refresh_licenses(session, catalog_root)
    assert log == []
    await refresh_licenses(session, catalog_root, apply=True)

    assert log == [f"advisory {identity}", "row lock"]


async def test_every_agreeing_bundle_is_named_in_the_evidence(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
) -> None:
    """Two registered bundles that agree are both reported, by catalog path, in
    one stable order."""
    name = canonical_import.manifest.dataset.name
    assert (
        await publisher_factory(valid_storage()).publish(canonical_import)
    ).status == "accepted"
    catalog_root = await _bundle(session, tmp_path, name, "- License: MIT\n", "b")
    await _bundle(session, tmp_path, name, "- License: MIT\n", "a")

    rows = await refresh_licenses(session, catalog_root)

    assert [row.action for row in rows] == ["update"]
    assert [path for path, _ in rows[0].evidence] == ["a/README.md", "b/README.md"]


async def test_apply_waits_for_a_concurrent_writer_and_keeps_its_license(
    race_engines: tuple[AsyncEngine, AsyncEngine], race_admin: str, tmp_path: Path
) -> None:
    """Two real backends: a writer holding the publisher's identity lock fills the
    licence; the refresh waits for its commit, then refuses to change it."""
    validated = await validated_import(
        write_unique_fixture(tmp_path / "dataset", uuid4().hex[:12]), tmp_path / "keep"
    )
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    first, second = (
        async_sessionmaker(engine, expire_on_commit=False) for engine in race_engines
    )
    publisher = PostgresDatasetPublisher(
        principal=admin_principal(race_admin),
        storage=valid_storage(),
        session_scope=concurrency.committed_session_scope(race_engines[0]),
        allow_legacy_unclassified=True,
    )
    assert (await publisher.publish(validated)).status == "accepted"
    async with first() as setup:
        catalog_root = await _bundle(setup, tmp_path, dataset.name, "- License: MIT\n")
        await setup.commit()
    mine = CanonicalDatasetPublication.name == dataset.name
    writer, refresher = second(), first()
    refresh = asyncio.create_task(asyncio.sleep(0, result=[]))
    try:
        await lock_publication_identity(
            writer, dataset.name, dataset.version, revision.kind, revision.value
        )
        await writer.execute(
            sa.update(CanonicalDatasetPublication)
            .where(mine)
            .values(license_expression="Apache-2.0", license_source="urn:other:writer")
        )
        refresh = asyncio.create_task(
            refresh_licenses(refresher, catalog_root, names=[dataset.name], apply=True)
        )
        waiting = not (await asyncio.wait({refresh}, timeout=1.0))[0]
        await writer.commit()
        rows = await asyncio.wait_for(refresh, timeout=60)
        await refresher.commit()
    finally:
        refresh.cancel()
        await writer.close()
        await refresher.close()

    assert waiting
    assert [(row.action, row.current) for row in rows] == [
        ("relicense_refused", "Apache-2.0")
    ]
    async with first() as check:
        stored = await check.execute(
            sa.select(
                CanonicalDatasetPublication.license_expression,
                CanonicalDatasetPublication.license_source,
            ).where(mine)
        )
        assert [tuple(row) for row in stored] == [("Apache-2.0", "urn:other:writer")]


async def test_bundles_of_one_dataset_are_read_one_at_a_time(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """However many bundles a name has, one file read is in flight, so the
    evidence byte limit bounds the whole command."""
    name = canonical_import.manifest.dataset.name
    assert (
        await publisher_factory(valid_storage()).publish(canonical_import)
    ).status == "accepted"
    for bundle in ("a", "b", "c"):
        catalog_root = await _bundle(
            session, tmp_path, name, "- License: MIT\n", bundle
        )
    seen: list[int] = []
    readers = 0
    guard = threading.Lock()
    read = dataset_license_refresh._read_definition_license

    def slow_read(*args: Any) -> Any:
        """Count the readers at work, then read as usual."""
        nonlocal readers
        with guard:
            readers += 1
        time.sleep(0.05)
        with guard:
            seen.append(readers)
            readers -= 1
        return read(*args)

    monkeypatch.setattr(dataset_license_refresh, "_read_definition_license", slow_read)

    rows = await refresh_licenses(session, catalog_root)

    assert [row.action for row in rows] == ["update"]
    assert seen == [1, 1, 1]
