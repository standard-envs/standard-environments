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
import z_harbor_dataset_concurrency_support as concurrency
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
from harbor_dataset_license_update_support import _published_row, _revise_manifest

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












