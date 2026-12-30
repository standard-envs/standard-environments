"""Build the Benchmark and Task indexes together and publish an immutable manifest."""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import shutil
import time
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args, get_type_hints
from uuid import UUID, uuid4

import sqlalchemy as sa
import tantivy
from pydantic import AwareDatetime, BaseModel, NonNegativeInt
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    BenchmarkEmpiricalMetrics,
    BenchmarkSearchDoc,
    FieldRole,
    SearchSurface,
    SearchV2Snapshot,
    TaskEmpiricalMetrics,
    TaskSearchDoc,
    build_benchmark_snapshot_query,
    build_task_snapshot_query,
    classify_task_visibility_scope,
    current_membership_snapshot_query,
    load_benchmark_search_metrics_for_audience,
    load_task_search_metrics_for_audience,
    parse_assigned_taxonomy,
    project_benchmark_doc,
    project_task_doc,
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
#: Rows streamed per batch off-loop (2026-12-29 QA-REL-5109: 129s loop stall).
_BATCH_ROWS = 1_000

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


def _elapsed_ms(started_at: float) -> int:
    """Return elapsed whole milliseconds since *started_at*."""
    return int((time.monotonic() - started_at) * 1000)


def _open_writer(path: Path, schema: tantivy.Schema) -> tantivy.IndexWriter:
    """Create a fresh single-threaded Tantivy writer under *path*."""
    path.mkdir(parents=True)
    index = tantivy.Index(schema, path=str(path))
    return index.writer(num_threads=1)


def _commit_writer(writer: tantivy.IndexWriter) -> None:
    """Commit buffered segments and wait for background merges to finish."""
    writer.commit()
    writer.wait_merging_threads()


def _unpacked_bytes(target: Path) -> int:
    """Count total bytes across every regular file under *target*."""
    return sum(path.stat().st_size for path in target.rglob("*") if path.is_file())


def _accumulate_memberships(
    rows: Sequence[Any],
    counts: Counter[UUID],
    memberships: dict[tuple[UUID, str], list[str]],
    dataset_id_strings: Mapping[UUID, str],
) -> int:
    """Record per-benchmark counts and interned task membership edges."""
    for row in rows:
        dataset_id = row.dataset_id
        dataset_id_str = dataset_id_strings.get(dataset_id) or str(dataset_id)
        memberships[(row.task_id, str(row.task_digest))].append(dataset_id_str)
        counts[dataset_id] += 1
    return len(rows)


class _OffLoopTaskWriter:
    """Own a Tantivy Task writer exclusively on worker threads."""

    def __init__(self, path: Path, schema: tantivy.Schema) -> None:
        """Bind target path and schema without opening the writer yet."""
        self._path = path
        self._schema = schema
        self._writer: tantivy.IndexWriter | None = None

    def _open_sync(self) -> None:
        """Open the Task writer off-loop and store it without returning it."""
        self._writer = _open_writer(self._path, self._schema)

    def _write_batch_sync(
        self,
        rows: Sequence[Any],
        task_metrics: Mapping[tuple[UUID, str], TaskEmpiricalMetrics],
        counts: Counter[UUID],
        memberships: dict[tuple[UUID, str], list[str]],
    ) -> int:
        """Project one streamed batch and add documents via the owned writer."""
        if self._writer is None:
            raise RuntimeError("task writer is closed")
        docs = (
            project_task_doc(
                row,
                metadata_document=row.document,
                assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
                empirical_metrics=task_metrics.get((row.task_id, str(row.digest))),
                visibility_scope=classify_task_visibility_scope(row),
            )
            for row in rows
        )
        for values in _documents(SearchSurface.TASK, docs, counts, memberships):
            self._writer.add_document(tantivy.Document.from_dict(values, self._schema))
        return len(rows)

    def _commit_sync(self) -> None:
        """Commit and merge the owned Task writer without binding a local."""
        if self._writer is None:
            raise RuntimeError("task writer is closed")
        self._writer.commit()
        self._writer.wait_merging_threads()

    def _close_sync(self) -> None:
        """Release the last reference to the Task writer on a worker thread."""
        self._writer = None

    async def write_batch(
        self,
        rows: Sequence[Any],
        task_metrics: Mapping[tuple[UUID, str], TaskEmpiricalMetrics],
        counts: Counter[UUID],
        memberships: dict[tuple[UUID, str], list[str]],
    ) -> int:
        """Project and index one streamed Task batch off the event loop."""
        return await shielded_thread(
            self._write_batch_sync, rows, task_metrics, counts, memberships
        )

    async def commit(self) -> None:
        """Commit and merge the Task index off the event loop."""
        await shielded_thread(self._commit_sync)


@asynccontextmanager
async def _open_task_writer(
    path: Path, schema: tantivy.Schema
) -> AsyncIterator[_OffLoopTaskWriter]:
    """Open and always drop the streaming Task writer on worker threads."""
    handle = _OffLoopTaskWriter(path, schema)
    try:
        await shielded_thread(handle._open_sync)
        yield handle
    finally:
        await shielded_thread(handle._close_sync)


def _write_benchmark_index(
    target: Path,
    benchmark_rows: Sequence[Any],
    benchmark_metrics: Mapping[UUID, BenchmarkEmpiricalMetrics],
    counts: Counter[UUID],
) -> None:
    """Project current benchmarks and commit the Benchmark Tantivy index."""
    schema = search_v2_schema(SearchSurface.BENCHMARK)
    writer = _open_writer(target / SearchSurface.BENCHMARK.value, schema)
    docs = (
        project_benchmark_doc(
            row, empirical_metrics=benchmark_metrics.get(row.dataset_id)
        )
        for row in benchmark_rows
    )
    for values in _documents(SearchSurface.BENCHMARK, docs, counts, {}):
        writer.add_document(tantivy.Document.from_dict(values, schema))
    _commit_writer(writer)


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
        schema = search_v2_schema(surface)
        writer = _open_writer(target / surface.value, schema)
        for values in _documents(surface, rows, counts, memberships):
            writer.add_document(tantivy.Document.from_dict(values, schema))
        _commit_writer(writer)
    return _unpacked_bytes(target)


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


async def _store_pair_and_manifest(
    target: Path,
    revisions: SearchV2Revisions,
    storage: ObjectStorage,
    *,
    benchmark_count: int,
    task_count: int,
    membership_count: int,
    unpacked_bytes: int,
) -> tuple[SearchV2Manifest, str]:
    """Upload the staged pair archive first, then store and return its manifest."""
    artifact = await joined(asyncio.create_task(storage.put_dir(target)))
    manifest = SearchV2Manifest(
        schema_version=SEARCH_V2_SCHEMA_VERSION,
        normalizer_version=SEARCH_V2_NORMALIZER_VERSION,
        taxonomy_version=_taxonomy_version(),
        content_generation=revisions.content_generation,
        access_generation=revisions.access_generation,
        benchmark_count=benchmark_count,
        task_count=task_count,
        membership_count=membership_count,
        built_at=datetime.now(UTC),
        artifact_digest=artifact.digest,
        unpacked_bytes=unpacked_bytes,
    )
    stored = await storage.put_bytes(
        manifest.model_dump_json().encode(), content_type="application/json"
    )
    return manifest, stored.digest


async def store_search_v2_snapshot(
    snapshot: SearchV2Snapshot,
    revisions: SearchV2Revisions,
    storage: ObjectStorage,
    workspace: Path,
) -> tuple[SearchV2Manifest, str]:
    """Store the pair first, then return its manifest and the manifest's own digest."""
    async with search_v2_pair_directory(workspace) as target:
        unpacked_bytes = await shielded_thread(_write_pair, snapshot, target)
        return await _store_pair_and_manifest(
            target,
            revisions,
            storage,
            benchmark_count=len(snapshot.benchmarks),
            task_count=len(snapshot.tasks),
            membership_count=len(snapshot.memberships),
            unpacked_bytes=unpacked_bytes,
        )


async def publish_search_v2_index(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    workspace: Path,
) -> tuple[SearchV2Manifest, str]:
    """Stream revisions and shared rows in one snapshot, then commit and upload."""
    started_at = time.monotonic()
    async with search_v2_pair_directory(workspace) as target:
        task_schema = search_v2_schema(SearchSurface.TASK)
        counts: Counter[UUID] = Counter()
        memberships: dict[tuple[UUID, str], list[str]] = defaultdict(list)
        membership_count = 0
        task_count = 0
        async with _open_task_writer(
            target / SearchSurface.TASK.value, task_schema
        ) as task_writer:
            async with sessionmaker() as session, session.begin():
                await session.execute(
                    sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                # Wait for catalog writers before the first read pins the snapshot.
                # Rolling back the savepoint releases the lock but keeps that snapshot.
                await session.execute(sa.text("SAVEPOINT search_v2_snapshot"))
                # PG18 SHARE lock needs UPDATE/DELETE/TRUNCATE/MAINTAIN on this table
                # (grant_runtime.sql or grant_search_v2_build.sql; SELECT-only fails).
                await session.execute(
                    sa.text("LOCK TABLE search_v2_index_versions IN SHARE MODE")
                )
                revisions = await read_search_v2_revisions(session)
                await session.execute(
                    sa.text("ROLLBACK TO SAVEPOINT search_v2_snapshot")
                )
                await session.execute(sa.text("RELEASE SAVEPOINT search_v2_snapshot"))

                benchmark_rows = (
                    await session.execute(build_benchmark_snapshot_query())
                ).all()
                dataset_ids = [row.dataset_id for row in benchmark_rows]
                dataset_id_strings = {did: str(did) for did in dataset_ids}
                benchmark_metrics = await load_benchmark_search_metrics_for_audience(
                    session, dataset_ids, audience="public"
                )
                if dataset_ids:
                    membership_stream = await session.stream(
                        current_membership_snapshot_query(
                            principal=None, dataset_ids=dataset_ids
                        )
                    )
                    try:
                        async for rows in membership_stream.partitions(_BATCH_ROWS):
                            membership_count += await shielded_thread(
                                _accumulate_memberships,
                                rows,
                                counts,
                                memberships,
                                dataset_id_strings,
                            )
                    finally:
                        await membership_stream.close()

                task_stream = await session.stream(build_task_snapshot_query())
                try:
                    # Stream directly into Tantivy inside the read-only tx (matching
                    # catalog_search_build.read_catalog_into): spooling 410k tasks
                    # would re-introduce the OOM/tmpfs exhaustion, the SHARE lock is
                    # already released, and commit/merge runs after the tx closes.
                    async for rows in task_stream.partitions(_BATCH_ROWS):
                        batch_keys = [(row.task_id, str(row.digest)) for row in rows]
                        task_metrics = await load_task_search_metrics_for_audience(
                            session, batch_keys, audience="public"
                        )
                        task_count += await task_writer.write_batch(
                            rows,
                            task_metrics,
                            counts,
                            memberships,
                        )
                finally:
                    await task_stream.close()

            snapshot_ms = _elapsed_ms(started_at)
            memberships.clear()
            commit_started = time.monotonic()
            await task_writer.commit()
            commit_ms = _elapsed_ms(commit_started)

        benchmark_started = time.monotonic()
        await shielded_thread(
            _write_benchmark_index,
            target,
            benchmark_rows,
            benchmark_metrics,
            counts,
        )
        benchmark_ms = _elapsed_ms(benchmark_started)
        unpacked_bytes = await shielded_thread(_unpacked_bytes, target)
        upload_started = time.monotonic()
        manifest, digest = await _store_pair_and_manifest(
            target,
            revisions,
            storage,
            benchmark_count=len(benchmark_rows),
            task_count=task_count,
            membership_count=membership_count,
            unpacked_bytes=unpacked_bytes,
        )
        upload_ms = _elapsed_ms(upload_started)

    logger.info(
        "search v2 index published: digest=%s content_gen=%d access_gen=%d "
        "benchmarks=%d tasks=%d memberships=%d unpacked_bytes=%d "
        "snapshot_ms=%d commit_ms=%d benchmark_ms=%d upload_ms=%d total_ms=%d",
        digest,
        manifest.content_generation,
        manifest.access_generation,
        manifest.benchmark_count,
        manifest.task_count,
        manifest.membership_count,
        manifest.unpacked_bytes,
        snapshot_ms,
        commit_ms,
        benchmark_ms,
        upload_ms,
        _elapsed_ms(started_at),
    )
    return manifest, digest
