"""Build the Benchmark and Task indexes together and publish an immutable manifest."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import shutil
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, get_args, get_type_hints
from uuid import UUID, uuid4

import sqlalchemy as sa
import tantivy
from pydantic import AwareDatetime, BaseModel, NonNegativeInt
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    BenchmarkSearchDoc,
    FieldRole,
    SearchSurface,
    SearchV2Snapshot,
    TaskSearchDoc,
    read_search_v2_build_snapshot,
)
from ge_api.services.search_v2_revisions import (
    SearchV2Revisions,
    read_search_v2_revisions,
)
from ge_core.layer_manifest import digest_bytes
from ge_core.models.common import Digest
from ge_core.ports.storage import ObjectStorage
from ge_core.task_taxonomy import TAXONOMY_REGISTRY
from ge_core.taxonomy_report import canonical_taxonomy_report_json
from ge_core.thread_work import joined, shielded_thread

logger = logging.getLogger(__name__)

SEARCH_V2_SCHEMA_VERSION = 2
SEARCH_V2_NORMALIZER_VERSION = 1

type RebuildReason = Literal[
    "schema_version_changed",
    "normalizer_version_changed",
    "taxonomy_version_changed",
    "content_generation_advanced",
]


class SearchV2Manifest(BaseModel, frozen=True):
    """The format, snapshot and CAS address of one complete index pair."""

    schema_version: int
    normalizer_version: int
    taxonomy_version: Digest
    content_generation: NonNegativeInt
    access_generation: NonNegativeInt
    benchmark_count: NonNegativeInt
    task_count: NonNegativeInt
    membership_count: NonNegativeInt
    built_at: AwareDatetime
    artifact_digest: Digest
    unpacked_bytes: NonNegativeInt


def _taxonomy_version() -> str:
    """Include edits to policy and term data within a named taxonomy version."""
    return digest_bytes(canonical_taxonomy_report_json(asdict(TAXONOMY_REGISTRY)))


def incompatible_format(manifest: SearchV2Manifest) -> RebuildReason | None:
    """Report a format the current reader cannot serve, regardless of freshness."""
    if manifest.schema_version != SEARCH_V2_SCHEMA_VERSION:
        return "schema_version_changed"
    if manifest.normalizer_version != SEARCH_V2_NORMALIZER_VERSION:
        return "normalizer_version_changed"
    if manifest.taxonomy_version != _taxonomy_version():
        return "taxonomy_version_changed"
    return None


def needs_rebuild(
    manifest: SearchV2Manifest, live_revisions: SearchV2Revisions
) -> RebuildReason | None:
    """Report the first format or content change that needs a new index."""
    if reason := incompatible_format(manifest):
        return reason
    if live_revisions.content_generation > manifest.content_generation:
        return "content_generation_advanced"
    return None


def search_v2_schema(surface: SearchSurface) -> tantivy.Schema:
    """Derive field names and roles from the registry and numbers from the row type."""
    builder = tantivy.SchemaBuilder()
    benchmark = surface is SearchSurface.BENCHMARK
    types = get_type_hints(BenchmarkSearchDoc if benchmark else TaskSearchDoc)
    for field in SEARCH_V2_FIELD_REGISTRY.for_surface(surface):
        if field.role is FieldRole.TEXT:
            builder.add_text_field(
                field.name,
                tokenizer_name="whitespace",
                index_option="position" if field.positional else "basic",
                stored=benchmark,
            )
        elif field.role is FieldRole.NUMERIC:
            annotation = types[field.name]
            if annotation is float or float in get_args(annotation):
                builder.add_float_field(
                    field.name, stored=True, fast=True, indexed=True
                )
            else:
                builder.add_integer_field(
                    field.name, stored=True, fast=True, indexed=True
                )
        else:
            _exact_field(builder, field.name)
    if benchmark:
        builder.add_integer_field(
            "member_task_count", stored=True, fast=True, indexed=True
        )
    else:
        _exact_field(builder, "member_dataset_ids")
    return builder.build()


def _exact_field(builder: tantivy.SchemaBuilder, name: str) -> None:
    """Preserve a literal as one term, including case and separators."""
    builder.add_text_field(
        name, tokenizer_name="raw", index_option="basic", stored=True, fast=True
    )


def _documents(
    surface: SearchSurface,
    rows: Iterable[BenchmarkSearchDoc | TaskSearchDoc],
    counts: Counter[UUID],
    memberships: dict[tuple[UUID, str], list[str]],
) -> Iterable[dict[str, object]]:
    """Combine the normalized projection with exact fields and pinned memberships."""
    fields = SEARCH_V2_FIELD_REGISTRY.for_surface(surface)
    for row in rows:
        values: dict[str, object] = dict(row.projected_text_fields())
        if isinstance(row, TaskSearchDoc):
            values.update(
                (name, list(terms))
                for name, terms in row.projected_facet_values().items()
            )
            values["member_dataset_ids"] = memberships.get(row.key, [])
        else:
            values["member_task_count"] = counts[row.dataset_id]
        for field in fields:
            if field.name in values:
                continue
            value = getattr(row, field.name)
            if value is None:
                continue
            if isinstance(value, datetime):
                value = value.isoformat()
            elif field.role is not FieldRole.NUMERIC:
                value = str(value)
            values[field.name] = value
        yield values


def _write_pair(snapshot: SearchV2Snapshot, target: Path) -> int:
    """Finish both indexes under the private staging path and count file bytes."""
    counts: Counter[UUID] = Counter()
    memberships: dict[tuple[UUID, str], list[str]] = defaultdict(list)
    for edge in snapshot.memberships:
        memberships[edge.task_key].append(str(edge.dataset_id))
        counts[edge.dataset_id] += 1

    for surface, rows in (
        (SearchSurface.BENCHMARK, snapshot.benchmarks),
        (SearchSurface.TASK, snapshot.tasks),
    ):
        path = target / surface.value
        path.mkdir(parents=True)
        schema = search_v2_schema(surface)
        index = tantivy.Index(schema, path=str(path))
        writer = index.writer(num_threads=1)
        for values in _documents(surface, rows, counts, memberships):
            writer.add_document(tantivy.Document.from_dict(values, schema))
        writer.commit()
        writer.wait_merging_threads()
    return sum(path.stat().st_size for path in target.rglob("*") if path.is_file())


def _remove_pair(path: Path) -> None:
    """Report cleanup failures without changing the search or upload result."""
    try:
        shutil.rmtree(path)
    except OSError:
        logger.warning("Could not remove search index pair at %s", path, exc_info=True)


def _claim_workspace(root: Path, folder: int) -> None:
    """Reclaim crashed pairs when no reader or builder holds the directory."""
    try:
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        with os.scandir(root) as entries:
            for entry in entries:
                if re.fullmatch(r"[0-9a-f]{32}", entry.name) and entry.is_dir(
                    follow_symlinks=False
                ):
                    _remove_pair(Path(entry.path))
    fcntl.flock(folder, fcntl.LOCK_SH)


@asynccontextmanager
async def search_v2_pair_directory(root: Path) -> AsyncIterator[Path]:
    """Hold a shared lock from before staging through the last use of the pair."""
    root.mkdir(parents=True, exist_ok=True)
    folder = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        await shielded_thread(_claim_workspace, root, folder)
        target = root / uuid4().hex
        target.mkdir()
        try:
            yield target
        finally:
            await shielded_thread(_remove_pair, target)
    finally:
        os.close(folder)


async def store_search_v2_snapshot(
    snapshot: SearchV2Snapshot,
    revisions: SearchV2Revisions,
    storage: ObjectStorage,
    workspace: Path,
) -> tuple[SearchV2Manifest, str]:
    """Store the pair first, then return its manifest and the manifest's own digest."""
    async with search_v2_pair_directory(workspace) as target:
        unpacked_bytes = await shielded_thread(_write_pair, snapshot, target)
        artifact = await joined(asyncio.create_task(storage.put_dir(target)))

    manifest = SearchV2Manifest(
        schema_version=SEARCH_V2_SCHEMA_VERSION,
        normalizer_version=SEARCH_V2_NORMALIZER_VERSION,
        taxonomy_version=_taxonomy_version(),
        content_generation=revisions.content_generation,
        access_generation=revisions.access_generation,
        benchmark_count=len(snapshot.benchmarks),
        task_count=len(snapshot.tasks),
        membership_count=len(snapshot.memberships),
        built_at=datetime.now(UTC),
        artifact_digest=artifact.digest,
        unpacked_bytes=unpacked_bytes,
    )
    stored = await storage.put_bytes(
        manifest.model_dump_json().encode(), content_type="application/json"
    )
    return manifest, stored.digest


async def publish_search_v2_index(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    workspace: Path,
) -> tuple[SearchV2Manifest, str]:
    """Read revisions and shared rows together, then build outside the transaction."""
    async with sessionmaker() as session, session.begin():
        await session.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        # Wait for catalog writers before the first read pins the snapshot.
        # Rolling back the savepoint releases the lock but keeps that snapshot.
        await session.execute(sa.text("SAVEPOINT search_v2_snapshot"))
        await session.execute(
            sa.text("LOCK TABLE search_v2_index_versions IN SHARE MODE")
        )
        revisions = await read_search_v2_revisions(session)
        await session.execute(sa.text("ROLLBACK TO SAVEPOINT search_v2_snapshot"))
        await session.execute(sa.text("RELEASE SAVEPOINT search_v2_snapshot"))
        snapshot = await read_search_v2_build_snapshot(session)
    return await store_search_v2_snapshot(snapshot, revisions, storage, workspace)
