"""Exercise Search v2 publication on synthetic projections and a local CAS."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import tantivy
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import search_v2_build as build
from ge_api.services import search_v2_projection as projection
from ge_api.services.search_v2_projection import (
    BenchmarkMembershipEdge,
    BenchmarkSearchDoc,
    SearchV2Snapshot,
    TaskSearchDoc,
    VisibilityScope,
)
from ge_api.services.search_v2_revisions import SearchV2Revisions
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import digest_bytes
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.storage import StoredObject

_REVISIONS = SearchV2Revisions(73, 9)


def _snapshot() -> SearchV2Snapshot:
    """Two publications share a superseded task and only one pins its successor."""
    benchmark = BenchmarkSearchDoc(
        dataset_id=uuid4(),
        name="studio/office-tools",
        organization="studio",
        basename="office-tools",
        title="Office_Tools",
        description="Review documents",
        source_published_at=datetime(2026, 3, 1, tzinfo=UTC),
        source_published_at_kind="paper_publication",
        source_published_at_source="https://example.org/article",
        signed_in_scored_run_count=8,
        public_scored_run_count=3,
        visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
        empirical_source="blended",
        empirical_model_count=4,
        empirical_strongest_score=0.9,
        empirical_weakest_score=0.25,
        empirical_mean_score=0.625,
        empirical_difficulty_band="medium",
        empirical_typical_runtime_sec=44.5,
        empirical_scored_task_count=9,
        empirical_total_task_count=10,
    )
    other = replace(
        benchmark,
        dataset_id=uuid4(),
        name="studio/inbox",
        basename="inbox",
        title="Inbox",
        signed_in_scored_run_count=None,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        empirical_source=None,
        empirical_model_count=None,
        empirical_strongest_score=None,
        empirical_weakest_score=None,
        empirical_mean_score=None,
        empirical_difficulty_band=None,
        empirical_typical_runtime_sec=None,
        empirical_scored_task_count=None,
        empirical_total_task_count=None,
    )
    old = TaskSearchDoc(
        task_id=uuid4(),
        digest="sha256:" + "a" * 64,
        organization="Example_Team",
        name="write-letter",
        title="Write a letter",
        is_superseded=True,
        visibility_scope=VisibilityScope.PUBLIC_BENCHMARK,
        summary="Send a note",
        generated_summary="Write a message",
        keywords=("email",),
        skills=("Letter_Writing",),
        tags=("mail",),
        mcp_hints=("Inbox-Assistant",),
        apps=("mail_client",),
        software=("sheet_editor",),
        declared_mcp_server_count=2,
        declared_agent_timeout_sec=120.5,
        difficulty="hard",
        domains=("business_operations",),
        taxonomy_labels=("Business Operations",),
        empirical_source="internal_ge",
        empirical_model_count=0,
        empirical_typical_runtime_sec=19.25,
    )
    current = replace(
        old,
        task_id=uuid4(),
        digest="sha256:" + "b" * 64,
        is_superseded=False,
        apps=(),
        mcps=("mail_client",),
        declared_mcp_server_count=1,
        difficulty="easy",
        observed_runtime_seconds=16.25,
        observed_runtime_timing="agent",
        observed_runtime_runs=3,
        observed_runtime_lineage="Example_Team/write-letter",
        empirical_source="public_leaderboard",
        empirical_model_count=3,
        empirical_strongest_score=0.75,
        empirical_weakest_score=0.0,
        empirical_mean_score=0.25,
        empirical_difficulty_band="hard",
        empirical_typical_runtime_sec=14.5,
    )
    return SearchV2Snapshot(
        benchmarks=(benchmark, other),
        tasks=(old, current),
        memberships=(
            BenchmarkMembershipEdge(benchmark.dataset_id, *old.key, ordinal=0),
            BenchmarkMembershipEdge(benchmark.dataset_id, *current.key, ordinal=1),
            BenchmarkMembershipEdge(other.dataset_id, *old.key, ordinal=0),
        ),
    )


def _read(index: tantivy.Index, field: str, key: UUID) -> tantivy.Document:
    """Find a stored document through its exact ID."""
    query = tantivy.Query.term_query(index.schema, field, str(key), "basic")
    searcher = index.searcher()
    [(_, address)] = searcher.search(query).hits
    return searcher.doc(address)


async def test_pair_round_trip(tmp_path: Path) -> None:
    """One manifest addresses the complete, searchable pair and its unpacked size."""
    storage = LocalFileStorage(tmp_path / "cas")
    workspace = tmp_path / "build"
    snapshot = _snapshot()
    manifest, digest = await build.store_search_v2_snapshot(
        snapshot, _REVISIONS, storage, workspace
    )
    payload = await storage.get_prefix(digest, await storage.stat(digest))
    assert digest_bytes(payload) == digest
    assert build.SearchV2Manifest.model_validate_json(payload) == manifest
    assert manifest.content_generation == 73
    assert manifest.access_generation == 9
    assert manifest.benchmark_count == 2
    assert manifest.task_count == 2
    assert manifest.membership_count == 3
    assert not list(workspace.glob("*"))
    target = tmp_path / "pair"
    await storage.extract_dir(manifest.artifact_digest, target)
    assert manifest.unpacked_bytes == sum(
        path.stat().st_size for path in target.rglob("*") if path.is_file()
    )
    assert (await storage.put_dir(target)).digest == manifest.artifact_digest

    benchmarks = tantivy.Index.open(str(target / "benchmark"))
    tasks = tantivy.Index.open(str(target / "task"))
    assert benchmarks.searcher().num_docs == 2
    assert tasks.searcher().num_docs == 2
    first, second = snapshot.benchmarks
    doc = _read(benchmarks, "dataset_id", first.dataset_id)
    assert doc["member_task_count"] == [2]
    assert doc["public_scored_run_count"] == [3]
    assert doc["signed_in_scored_run_count"] == [8]
    assert doc["source_published_at"] == ["2026-03-01T00:00:00+00:00"]
    assert doc["source_published_at_kind"] == ["paper_publication"]
    assert doc["empirical_source"] == ["blended"]
    assert doc["empirical_model_count"] == [4]
    assert doc["empirical_strongest_score"] == [0.9]
    assert doc["empirical_weakest_score"] == [0.25]
    assert doc["empirical_mean_score"] == [0.625]
    assert doc["empirical_difficulty_band"] == ["medium"]
    assert doc["empirical_typical_runtime_sec"] == [44.5]
    assert doc["empirical_scored_task_count"] == [9]
    assert doc["empirical_total_task_count"] == [10]
    other = _read(benchmarks, "dataset_id", second.dataset_id)
    assert other["member_task_count"] == [1]
    assert other.get_first("source_published_at") is None
    assert other.get_first("signed_in_scored_run_count") is None
    assert other.get_first("empirical_source") is None
    assert other.get_first("empirical_difficulty_band") is None
    assert other.get_first("empirical_mean_score") is None
    assert other.get_first("empirical_scored_task_count") is None
    bench_searcher = benchmarks.searcher()
    bench_scored = bench_searcher.search(
        tantivy.Query.exists_query("empirical_mean_score")
    ).hits
    assert len(bench_scored) == 1
    assert bench_searcher.fast_field_values(
        "empirical_mean_score", [bench_scored[0][1]]
    ) == [0.625]
    assert bench_searcher.fast_field_values(
        "empirical_scored_task_count", [bench_scored[0][1]]
    ) == [9]
    assert bench_searcher.doc_freq("empirical_difficulty_band", "medium") == 1
    title = tantivy.Query.phrase_query(benchmarks.schema, "title", ["office", "tools"])
    assert len(bench_searcher.search(title).hits) == 1

    old, current = snapshot.tasks
    pinned = _read(tasks, "task_id", old.task_id)
    assert pinned["digest"] == [old.digest]
    assert pinned.get_first("name") == "write letter"
    assert pinned.get_first("skills") == "letter writing"
    assert pinned.get_first("generated_summary") == "write a message"
    assert pinned["organization"] == ["Example_Team"]
    assert pinned["visibility_scope"] == ["public_benchmark"]
    assert pinned["apps"] == ["mail_client"]
    assert pinned["is_superseded"] == ["true"]
    assert set(pinned["member_dataset_ids"]) == {
        str(first.dataset_id),
        str(second.dataset_id),
    }
    assert pinned["declared_agent_timeout_sec"] == [120.5]
    assert pinned["declared_mcp_server_count"] == [2]
    assert pinned["difficulty"] == ["hard"]
    assert pinned["empirical_source"] == ["internal_ge"]
    assert pinned["empirical_model_count"] == [0]
    assert pinned["empirical_typical_runtime_sec"] == [19.25]
    assert pinned.get_first("empirical_mean_score") is None
    assert pinned.get_first("empirical_difficulty_band") is None
    assert pinned.get_first("observed_runtime_seconds") is None
    assert pinned.get_first("mcps") is None
    latest = _read(tasks, "task_id", current.task_id)
    assert latest["member_dataset_ids"] == [str(first.dataset_id)]
    assert latest["mcps"] == ["mail_client"]
    assert latest.get_first("apps") is None
    assert latest["difficulty"] == ["easy"]
    assert latest["empirical_source"] == ["public_leaderboard"]
    assert latest["empirical_model_count"] == [3]
    assert latest["empirical_strongest_score"] == [0.75]
    assert latest["empirical_weakest_score"] == [0.0]
    assert latest["empirical_mean_score"] == [0.25]
    assert latest["empirical_difficulty_band"] == ["hard"]
    assert latest["empirical_typical_runtime_sec"] == [14.5]
    assert latest["observed_runtime_timing"] == ["agent"]
    assert latest["observed_runtime_lineage"] == ["Example_Team/write-letter"]
    searcher = tasks.searcher()
    assert searcher.doc_freq("difficulty", "easy") == 1
    assert searcher.doc_freq("difficulty", "hard") == 1
    assert searcher.doc_freq("empirical_difficulty_band", "hard") == 1
    assert searcher.doc_freq("empirical_difficulty_band", "easy") == 0
    assert searcher.doc_freq("apps", "mail_client") == 1
    assert searcher.doc_freq("apps", "sheet_editor") == 0
    assert searcher.doc_freq("mcps", "mail_client") == 1
    assert searcher.doc_freq("mcps", "inbox") == 0
    assert searcher.doc_freq("software", "editor") == 2
    for field, left, right in (
        ("skills", "letter", "writing"),
        ("mcp_hints", "inbox", "assistant"),
        ("taxonomy_text", "business", "operations"),
        ("summary", "a", "note"),
        ("generated_summary", "a", "message"),
    ):
        phrase = tantivy.Query.phrase_query(tasks.schema, field, [left, right])
        assert len(searcher.search(phrase).hits) == 2
    measured = searcher.search(
        tantivy.Query.exists_query("observed_runtime_seconds")
    ).hits
    assert len(measured) == 1
    assert searcher.fast_field_values("observed_runtime_seconds", [measured[0][1]]) == [
        16.25
    ]
    scored_tasks = searcher.search(
        tantivy.Query.exists_query("empirical_mean_score")
    ).hits
    assert len(scored_tasks) == 1
    assert searcher.fast_field_values("empirical_mean_score", [scored_tasks[0][1]]) == [
        0.25
    ]
    assert searcher.fast_field_values(
        "empirical_model_count", [scored_tasks[0][1]]
    ) == [3]
    empirical_runtimes = searcher.search(
        tantivy.Query.exists_query("empirical_typical_runtime_sec")
    ).hits
    assert len(empirical_runtimes) == 2


async def test_rebuild_for_format_taxonomy_or_new_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Permission-only changes and older revisions leave a compatible pair usable."""
    storage = LocalFileStorage(tmp_path / "cas")
    manifest, _ = await build.store_search_v2_snapshot(
        SearchV2Snapshot((), (), ()), _REVISIONS, storage, tmp_path / "build"
    )
    target = tmp_path / "empty"
    await storage.extract_dir(manifest.artifact_digest, target)
    for surface in ("task", "benchmark"):
        assert tantivy.Index.open(str(target / surface)).searcher().num_docs == 0
    assert build.needs_rebuild(manifest, _REVISIONS) is None
    assert build.needs_rebuild(manifest, SearchV2Revisions(73, 10)) is None
    assert build.needs_rebuild(manifest, SearchV2Revisions(72, 9)) is None
    assert (
        build.needs_rebuild(manifest, SearchV2Revisions(74, 9))
        == "content_generation_advanced"
    )
    assert build.SEARCH_V2_SCHEMA_VERSION == 3
    assert manifest.schema_version == 3
    old_schema = manifest.model_copy(update={"schema_version": 2})
    old_normalizer = manifest.model_copy(update={"normalizer_version": 0})
    assert build.incompatible_format(old_schema) == "schema_version_changed"
    assert build.needs_rebuild(old_schema, _REVISIONS) == "schema_version_changed"
    assert (
        build.needs_rebuild(old_normalizer, _REVISIONS) == "normalizer_version_changed"
    )
    registry = build.TAXONOMY_REGISTRY
    first, *rest = registry.terms
    edited = replace(registry, terms=(replace(first, label="New label"), *rest))
    monkeypatch.setattr(build, "TAXONOMY_REGISTRY", edited)
    assert build.needs_rebuild(manifest, _REVISIONS) == "taxonomy_version_changed"


@pytest.mark.timeout(5, func_only=True)
async def test_builder_reclaims_abandoned_staging_and_preserves_active_upload(
    tmp_path: Path,
) -> None:
    """A second builder can use the workspace during the first upload."""
    workspace = tmp_path / "build"
    abandoned = workspace / uuid4().hex / "benchmark"
    abandoned.mkdir(parents=True)
    peer = LocalFileStorage(tmp_path / "cas")
    snapshot = _snapshot()

    class Storage(LocalFileStorage):
        """Start a second publication while the first pair is on disk."""

        async def put_dir(self, source: Path, **kwargs: object) -> StoredObject:
            """Require the pending upload to survive the second build."""
            assert not abandoned.parent.exists()
            await build.store_search_v2_snapshot(snapshot, _REVISIONS, peer, workspace)
            assert (source / "task").is_dir()
            return await super().put_dir(source)

    await build.store_search_v2_snapshot(
        snapshot, _REVISIONS, Storage(tmp_path / "cas"), workspace
    )
    assert not list(workspace.iterdir())


async def test_failed_pair_upload_leaves_no_manifest_or_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive write failure propagates before a manifest becomes visible."""
    storage = LocalFileStorage(tmp_path / "cas")
    workspace = tmp_path / "build"
    monkeypatch.setattr(storage, "put_dir", AsyncMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        await build.store_search_v2_snapshot(
            _snapshot(), _REVISIONS, storage, workspace
        )
    assert not list(workspace.glob("*"))
    assert [digest async for digest in storage.iter_digests()] == []


async def test_publish_reads_counts_and_documents_in_one_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read revisions and streams in one transaction, then commit and upload after."""
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    factory = MagicMock(return_value=session)
    bench = _snapshot().benchmarks[0]
    row = SimpleNamespace(
        dataset_id=bench.dataset_id,
        name=bench.name,
        org=bench.organization,
        description=bench.description,
        source_published_at=bench.source_published_at,
        source_published_at_kind=bench.source_published_at_kind,
        source_published_at_source=bench.source_published_at_source,
        signed_in_scored_run_count=bench.signed_in_scored_run_count,
        public_scored_run_count=bench.public_scored_run_count,
    )
    counters = MagicMock()
    counters.one.return_value = (73, 9)
    publications = MagicMock()
    publications.all.return_value = [row]
    empty = MagicMock()
    empty.all.return_value = []
    results = iter([counters, publications, empty])
    streamed_statements: list[sa.Select] = []
    opened_streams: list[_FakePartitionStream] = []
    transaction = session.begin.return_value

    async def execute(statement: object) -> MagicMock | None:
        """Reject any read outside the original transaction."""
        assert transaction.__aenter__.await_count == 1
        assert not transaction.__aexit__.await_count
        if isinstance(statement, sa.Select):
            return next(results)
        return None

    async def stream(statement: sa.Select) -> _FakePartitionStream:
        """Record streamed statements inside the active transaction."""
        assert transaction.__aenter__.await_count == 1
        assert not transaction.__aexit__.await_count
        streamed_statements.append(statement)
        part = _FakePartitionStream([])
        opened_streams.append(part)
        return part

    real_task_commit = build._OffLoopTaskWriter._commit_sync
    real_commit = build._commit_writer
    real_write_benchmarks = build._write_benchmark_index
    post_tx_steps: list[str] = []

    def observed_task_commit(writer_handle: build._OffLoopTaskWriter) -> None:
        """Require Task index commit/merge to run after the PG transaction closes."""
        assert transaction.__aexit__.await_count == 1
        post_tx_steps.append("commit_task")
        real_task_commit(writer_handle)

    def observed_commit(writer: tantivy.IndexWriter) -> None:
        """Require Tantivy commits/merges to run after the PG transaction closes."""
        assert transaction.__aexit__.await_count == 1
        post_tx_steps.append("commit_writer")
        real_commit(writer)

    def observed_write_benchmarks(*args: object, **kwargs: object) -> None:
        """Require Benchmark index write to run after the PG transaction closes."""
        assert transaction.__aexit__.await_count == 1
        post_tx_steps.append("write_benchmark")
        real_write_benchmarks(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(build._OffLoopTaskWriter, "_commit_sync", observed_task_commit)
    monkeypatch.setattr(build, "_commit_writer", observed_commit)
    monkeypatch.setattr(build, "_write_benchmark_index", observed_write_benchmarks)

    class Storage(LocalFileStorage):
        """Observe the transaction boundary at the external write."""

        async def put_dir(self, source: Path, **kwargs: object) -> StoredObject:
            """Require the snapshot to be released before the archive is stored."""
            assert transaction.__aexit__.await_count == 1
            post_tx_steps.append("put_dir")
            return await super().put_dir(source)

    session.execute.side_effect = execute
    session.stream.side_effect = stream
    storage = Storage(tmp_path / "cas")
    manifest, _ = await build.publish_search_v2_index(
        factory, storage, tmp_path / "build"
    )
    assert manifest.benchmark_count == 1
    assert manifest.task_count == manifest.membership_count == 0
    assert (manifest.content_generation, manifest.access_generation) == (73, 9)
    assert factory.call_count == session.begin.call_count == 1
    assert post_tx_steps == [
        "commit_task",
        "write_benchmark",
        "commit_writer",
        "put_dir",
    ]
    assert len(opened_streams) == 2
    assert all(part.closed for part in opened_streams)
    assert "REPEATABLE READ READ ONLY" in str(
        session.execute.await_args_list[0].args[0]
    )
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert str(statements[1]) == "SAVEPOINT search_v2_snapshot"
    assert str(statements[2]) == "LOCK TABLE search_v2_index_versions IN SHARE MODE"
    assert "FROM search_v2_revisions" in str(statements[3])
    assert str(statements[4]) == "ROLLBACK TO SAVEPOINT search_v2_snapshot"
    assert str(statements[5]) == "RELEASE SAVEPOINT search_v2_snapshot"
    publications_query, bench_metrics_query = statements[6:]
    members_query, tasks_query = streamed_statements
    signed_in = publications_query.selected_columns.signed_in_scored_run_count
    assert signed_in.table is not None
    assert signed_in.table.name == "canonical_dataset_publications"
    dialect = postgresql.dialect()
    assert tasks_query.whereclause is not None
    task_filter = str(tasks_query.whereclause.compile(dialect=dialect))
    assert "custom_benchmark_tasks" in task_filter
    assert "tasks.visibility" in task_filter
    assert "task_shares" not in task_filter
    assert "custom_benchmark_tasks" in str(
        tasks_query.selected_columns.is_community_member.compile(dialect=dialect)
    )
    assert members_query.whereclause is not None
    membership_filter = str(members_query.whereclause.compile(dialect=dialect))
    assert "custom_benchmark_tasks" not in membership_filter
    assert "tasks.visibility" in membership_filter
    metrics_sql = str(
        bench_metrics_query.compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}
        )
    )
    assert "FROM benchmark_search_metrics" in metrics_sql
    assert "benchmark_search_metrics.audience = 'public'" in metrics_sql
    assert "'signed_in'" not in metrics_sql


class _FakePartitionStream:
    """Fake SQLAlchemy AsyncResult supporting `.partitions(size)` and `.close()`."""

    def __init__(
        self, rows: Sequence[object], *, fail_on_batch: int | None = None
    ) -> None:
        """Store *rows* to yield in fixed-size chunks, optionally raising."""
        self._rows = list(rows)
        self._fail_on_batch = fail_on_batch
        self.closed = False
        self.batch_sizes: list[int] = []

    async def partitions(self, size: int):
        """Yield slices of *size* rows asynchronously."""
        for batch_index, start in enumerate(range(0, len(self._rows), size)):
            if self._fail_on_batch is not None and batch_index == self._fail_on_batch:
                raise RuntimeError("stream interrupted")
            await asyncio.sleep(0)
            chunk = self._rows[start : start + size]
            self.batch_sizes.append(len(chunk))
            yield chunk

    async def close(self) -> None:
        """Mark the stream closed."""
        self.closed = True


@pytest.mark.timeout(5, func_only=True)
async def test_publish_keeps_event_loop_responsive_during_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Event loop canary ticks while `publish_search_v2_index` streams batches."""
    monkeypatch.setattr(build, "_BATCH_ROWS", 2)
    dataset_id = uuid4()
    bench_row = SimpleNamespace(
        dataset_id=dataset_id,
        name="studio/office-tools",
        org="studio",
        description="Review documents",
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=2,
        public_scored_run_count=1,
    )
    task_rows = [
        SimpleNamespace(
            task_id=uuid4(),
            digest=f"sha256:{i:064x}",
            org="studio",
            name=f"task-secret-{i}",
            title=f"Task {i}",
            summary="Work item",
            domain="software_engineering",
            category="coding",
            difficulty="medium",
            tags=["cli"],
            app_slugs=["slack"],
            declared_agent_timeout_sec=60.0,
            declared_mcp_servers=1,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document={"judgment": {"summary": f"Generated {i}", "keywords": ["slack"]}},
            assigned=["domain:software_engineering"],
            is_community_member=False,
            is_returned_fork=False,
        )
        for i in range(5)
    ]
    member_rows = [
        SimpleNamespace(
            dataset_id=dataset_id,
            task_id=row.task_id,
            task_digest=row.digest,
            ordinal=idx,
        )
        for idx, row in enumerate(task_rows)
    ]

    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    factory = MagicMock(return_value=session)
    dialect = postgresql.dialect()
    opened_streams: list[_FakePartitionStream] = []

    def _result(rows: Sequence[object]) -> MagicMock:
        res = MagicMock()
        res.all.return_value = list(rows)
        return res

    async def execute(statement: object) -> MagicMock | None:
        if not isinstance(statement, sa.Select):
            return None
        sql = str(statement.compile(dialect=dialect))
        if "FROM search_v2_revisions" in sql:
            res = MagicMock()
            res.one.return_value = (11, 2)
            return res
        if "FROM canonical_dataset_publications" in sql:
            return _result([bench_row])
        if "FROM canonical_dataset_tasks" in sql:
            return _result(member_rows)
        if "FROM tasks" in sql:
            return _result(task_rows)
        return _result([])

    async def stream(statement: sa.Select[Any]) -> _FakePartitionStream:
        sql = str(statement.compile(dialect=dialect))
        if "FROM canonical_dataset_tasks" in sql:
            part = _FakePartitionStream(member_rows)
        elif "FROM tasks" in sql:
            part = _FakePartitionStream(task_rows)
        else:
            raise AssertionError(f"unexpected stream query: {sql}")
        opened_streams.append(part)
        return part

    session.execute.side_effect = execute
    session.stream.side_effect = stream

    loop_thread = threading.get_ident()
    projection_threads: set[int] = set()
    projection_active = threading.Event()
    ticked_during_projection = threading.Event()
    ticks_during_projection = 0
    stop_canary = asyncio.Event()

    real_project = build.project_task_doc

    def guarded_project(*args: object, **kwargs: object) -> TaskSearchDoc:
        projection_threads.add(threading.get_ident())
        projection_active.set()
        try:
            ticked_during_projection.wait(timeout=0.2)
            return real_project(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            projection_active.clear()

    monkeypatch.setattr(projection, "project_task_doc", guarded_project)
    monkeypatch.setattr(build, "project_task_doc", guarded_project)

    async def canary() -> None:
        nonlocal ticks_during_projection
        while not stop_canary.is_set():
            if projection_active.is_set():
                ticks_during_projection += 1
                if ticks_during_projection >= 5:
                    ticked_during_projection.set()
            await asyncio.sleep(0.001)

    canary_task = asyncio.create_task(canary())
    try:
        storage = LocalFileStorage(tmp_path / "cas")
        with caplog.at_level("INFO", logger=build.__name__):
            manifest, _ = await build.publish_search_v2_index(
                factory, storage, tmp_path / "build"
            )
    finally:
        stop_canary.set()
        await canary_task

    assert manifest.task_count == 5
    assert manifest.membership_count == 5
    assert ticked_during_projection.is_set()
    assert ticks_during_projection >= 5
    assert projection_threads and loop_thread not in projection_threads
    assert [part.batch_sizes for part in opened_streams] == [[2, 2, 1], [2, 2, 1]]
    assert all(part.closed for part in opened_streams)
    published_logs = [
        rec.getMessage()
        for rec in caplog.records
        if "search v2 index published:" in rec.getMessage()
    ]
    assert len(published_logs) == 1
    assert "tasks=5" in published_logs[0]
    assert "memberships=5" in published_logs[0]
    assert "office-tools" not in published_logs[0]
    assert "task-secret" not in published_logs[0]


async def test_streaming_publish_matches_store_search_v2_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-batch streaming publish produces identical Tantivy docs and counts."""
    monkeypatch.setattr(build, "_BATCH_ROWS", 2)
    b1_id, b2_id = uuid4(), uuid4()
    bench_rows = [
        SimpleNamespace(
            dataset_id=b1_id,
            name="studio/office-tools",
            org="studio",
            description="Review documents",
            source_published_at=datetime(2026, 3, 1, tzinfo=UTC),
            source_published_at_kind="paper_publication",
            source_published_at_source="https://example.org/article",
            signed_in_scored_run_count=8,
            public_scored_run_count=3,
        ),
        SimpleNamespace(
            dataset_id=b2_id,
            name="studio/inbox",
            org="studio",
            description="Inbox tasks",
            source_published_at=None,
            source_published_at_kind=None,
            source_published_at_source=None,
            signed_in_scored_run_count=0,
            public_scored_run_count=0,
        ),
    ]
    task_rows = [
        SimpleNamespace(
            task_id=uuid4(),
            digest="sha256:" + "a" * 64,
            org="Example_Team",
            name="write-letter",
            title="Write a letter",
            summary="Send a note",
            domain="business_operations",
            category=None,
            difficulty="hard",
            tags=["mail"],
            app_slugs=["mail_client"],
            declared_agent_timeout_sec=120.5,
            declared_mcp_servers=2,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=uuid4(),
            document={
                "judgment": {
                    "summary": "Write a message",
                    "keywords": ["email"],
                    "skills": ["Letter_Writing"],
                    "software": ["sheet_editor"],
                },
                "mcp": {"hints": ["Inbox-Assistant"]},
            },
            assigned=["domain:business_operations"],
            is_community_member=False,
            is_returned_fork=False,
        ),
        SimpleNamespace(
            task_id=uuid4(),
            digest="sha256:" + "b" * 64,
            org="Example_Team",
            name="reply-mail",
            title="Reply to mail",
            summary="Answer inbox",
            domain=None,
            category="coding",
            difficulty="easy",
            tags=["inbox"],
            app_slugs=[],
            declared_agent_timeout_sec=90.0,
            declared_mcp_servers=1,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document={
                "judgment": {"summary": "Reply quickly", "keywords": ["slack"]},
                "mcp": {"servers": [{"name": "mail_client"}]},
            },
            assigned=None,
            is_community_member=False,
            is_returned_fork=False,
        ),
        SimpleNamespace(
            task_id=uuid4(),
            digest="sha256:" + "c" * 64,
            org="Community_Org",
            name="community-check",
            title="Community check",
            summary="Verify setup",
            domain="software_engineering",
            category="debugging",
            difficulty=None,
            tags=None,
            app_slugs=["slack"],
            declared_agent_timeout_sec=None,
            declared_mcp_servers=None,
            visibility=TaskVisibility.PRIVATE,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document=None,
            assigned=["domain:software_engineering", "capability:debugging"],
            is_community_member=True,
            is_returned_fork=False,
        ),
    ]
    member_rows = [
        SimpleNamespace(
            dataset_id=b1_id,
            task_id=task_rows[0].task_id,
            task_digest=task_rows[0].digest,
            ordinal=0,
        ),
        SimpleNamespace(
            dataset_id=b1_id,
            task_id=task_rows[1].task_id,
            task_digest=task_rows[1].digest,
            ordinal=1,
        ),
        SimpleNamespace(
            dataset_id=b2_id,
            task_id=task_rows[0].task_id,
            task_digest=task_rows[0].digest,
            ordinal=0,
        ),
    ]
    bench_metric_rows = [
        SimpleNamespace(
            dataset_id=b1_id,
            source="blended",
            model_count=4,
            strongest_score=0.9,
            weakest_score=0.25,
            mean_score=0.625,
            difficulty_band="medium",
            typical_runtime_sec=44.5,
            scored_task_count=2,
            total_task_count=2,
        )
    ]
    task_metric_rows = [
        SimpleNamespace(
            task_id=task_rows[0].task_id,
            digest=task_rows[0].digest,
            source="internal_ge",
            model_count=0,
            strongest_score=None,
            weakest_score=None,
            mean_score=None,
            difficulty_band=None,
            typical_runtime_sec=19.25,
        ),
        SimpleNamespace(
            task_id=task_rows[1].task_id,
            digest=task_rows[1].digest,
            source="public_leaderboard",
            model_count=3,
            strongest_score=0.75,
            weakest_score=0.0,
            mean_score=0.25,
            difficulty_band="hard",
            typical_runtime_sec=14.5,
        ),
    ]
    dialect = postgresql.dialect()

    def _make_session() -> MagicMock:
        session = MagicMock(spec=AsyncSession)
        session.__aenter__.return_value = session

        def _result(rows: Sequence[object]) -> MagicMock:
            res = MagicMock()
            res.all.return_value = list(rows)
            return res

        async def execute(statement: object) -> MagicMock | None:
            if not isinstance(statement, sa.Select):
                return None
            sql = str(statement.compile(dialect=dialect))
            if "FROM search_v2_revisions" in sql:
                res = MagicMock()
                res.one.return_value = (73, 9)
                return res
            if "FROM canonical_dataset_publications" in sql:
                return _result(bench_rows)
            if "FROM benchmark_search_metrics" in sql:
                return _result(bench_metric_rows)
            if "FROM canonical_dataset_tasks" in sql:
                return _result(member_rows)
            if "FROM tasks" in sql:
                return _result(task_rows)
            if "FROM task_search_metrics" in sql:
                return _result(task_metric_rows)
            return _result([])

        async def stream(statement: sa.Select[Any]) -> _FakePartitionStream:
            sql = str(statement.compile(dialect=dialect))
            if "FROM canonical_dataset_tasks" in sql:
                return _FakePartitionStream(member_rows)
            if "FROM tasks" in sql:
                return _FakePartitionStream(task_rows)
            raise AssertionError(f"unexpected stream query: {sql}")

        session.execute.side_effect = execute
        session.stream.side_effect = stream
        return session

    ref_storage = LocalFileStorage(tmp_path / "ref-cas")
    ref_snapshot = await projection.read_search_v2_build_snapshot(_make_session())
    ref_manifest, _ = await build.store_search_v2_snapshot(
        ref_snapshot, _REVISIONS, ref_storage, tmp_path / "ref-build"
    )

    stream_storage = LocalFileStorage(tmp_path / "stream-cas")
    stream_manifest, _ = await build.publish_search_v2_index(
        MagicMock(return_value=_make_session()),
        stream_storage,
        tmp_path / "stream-build",
    )

    assert stream_manifest.schema_version == ref_manifest.schema_version
    assert stream_manifest.normalizer_version == ref_manifest.normalizer_version
    assert stream_manifest.taxonomy_version == ref_manifest.taxonomy_version
    assert stream_manifest.content_generation == ref_manifest.content_generation == 73
    assert stream_manifest.access_generation == ref_manifest.access_generation == 9
    assert stream_manifest.benchmark_count == ref_manifest.benchmark_count == 2
    assert stream_manifest.task_count == ref_manifest.task_count == 3
    assert stream_manifest.membership_count == ref_manifest.membership_count == 3

    ref_dir = tmp_path / "ref-extracted"
    stream_dir = tmp_path / "stream-extracted"
    await ref_storage.extract_dir(ref_manifest.artifact_digest, ref_dir)
    await stream_storage.extract_dir(stream_manifest.artifact_digest, stream_dir)
    assert stream_manifest.unpacked_bytes == sum(
        p.stat().st_size for p in stream_dir.rglob("*") if p.is_file()
    )

    ref_bench = tantivy.Index.open(str(ref_dir / "benchmark"))
    stream_bench = tantivy.Index.open(str(stream_dir / "benchmark"))
    for row in bench_rows:
        assert (
            _read(stream_bench, "dataset_id", row.dataset_id).to_dict()
            == _read(ref_bench, "dataset_id", row.dataset_id).to_dict()
        )

    ref_task = tantivy.Index.open(str(ref_dir / "task"))
    stream_task = tantivy.Index.open(str(stream_dir / "task"))
    for row in task_rows:
        assert (
            _read(stream_task, "task_id", row.task_id).to_dict()
            == _read(ref_task, "task_id", row.task_id).to_dict()
        )
    for field, term in (
        ("mcps", "mail_client"),
        ("apps", "slack"),
        ("empirical_difficulty_band", "hard"),
        ("visibility_scope", "community_public"),
    ):
        assert stream_task.searcher().doc_freq(
            field, term
        ) == ref_task.searcher().doc_freq(field, term)


async def test_streaming_publish_cleans_up_on_stream_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mid-stream failure closes cursors, clears scratch, and writes no manifest."""
    monkeypatch.setattr(build, "_BATCH_ROWS", 1)
    task_rows = [
        SimpleNamespace(
            task_id=uuid4(),
            digest=f"sha256:{i:064x}",
            org="studio",
            name=f"task-{i}",
            title=f"Task {i}",
            summary=None,
            domain=None,
            category=None,
            difficulty=None,
            tags=None,
            app_slugs=None,
            declared_agent_timeout_sec=None,
            declared_mcp_servers=None,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document=None,
            assigned=None,
            is_community_member=False,
            is_returned_fork=False,
        )
        for i in range(2)
    ]
    failing_stream = _FakePartitionStream(task_rows, fail_on_batch=1)
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    dialect = postgresql.dialect()

    async def execute(statement: object) -> MagicMock | None:
        if not isinstance(statement, sa.Select):
            return None
        sql = str(statement.compile(dialect=dialect))
        if "FROM search_v2_revisions" in sql:
            res = MagicMock()
            res.one.return_value = (1, 1)
            return res
        res = MagicMock()
        res.all.return_value = []
        return res

    session.execute.side_effect = execute
    session.stream.return_value = failing_stream
    storage = LocalFileStorage(tmp_path / "cas")
    workspace = tmp_path / "build"

    with pytest.raises(RuntimeError, match="stream interrupted"):
        await build.publish_search_v2_index(
            MagicMock(return_value=session), storage, workspace
        )
    assert failing_stream.closed
    assert not list(workspace.glob("*"))
    assert [digest async for digest in storage.iter_digests()] == []


async def test_streaming_publish_drops_uncommitted_writer_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream failure drops the uncommitted Task writer off the event loop."""
    loop_thread = threading.get_ident()
    dropped_threads: list[int] = []

    class _TrackedWriter:
        """Record which thread releases the last reference to the writer."""

        def add_document(self, _doc: object) -> None:
            pass

        def __del__(self) -> None:
            dropped_threads.append(threading.get_ident())

    def open_tracked_writer(path: Path, _schema: tantivy.Schema) -> _TrackedWriter:
        path.mkdir(parents=True)
        return _TrackedWriter()

    monkeypatch.setattr(build, "_open_writer", open_tracked_writer)
    monkeypatch.setattr(build, "_BATCH_ROWS", 1)
    task_rows = [
        SimpleNamespace(
            task_id=uuid4(),
            digest=f"sha256:{i:064x}",
            org="studio",
            name=f"task-{i}",
            title=f"Task {i}",
            summary=None,
            domain=None,
            category=None,
            difficulty=None,
            tags=None,
            app_slugs=None,
            declared_agent_timeout_sec=None,
            declared_mcp_servers=None,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document=None,
            assigned=None,
            is_community_member=False,
            is_returned_fork=False,
        )
        for i in range(2)
    ]
    failing_stream = _FakePartitionStream(task_rows, fail_on_batch=1)
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    dialect = postgresql.dialect()

    async def execute(statement: object) -> MagicMock | None:
        if not isinstance(statement, sa.Select):
            return None
        sql = str(statement.compile(dialect=dialect))
        if "FROM search_v2_revisions" in sql:
            res = MagicMock()
            res.one.return_value = (1, 1)
            return res
        res = MagicMock()
        res.all.return_value = []
        return res

    session.execute.side_effect = execute
    session.stream.return_value = failing_stream

    with pytest.raises(RuntimeError, match="stream interrupted"):
        await build.publish_search_v2_index(
            MagicMock(return_value=session),
            LocalFileStorage(tmp_path / "cas"),
            tmp_path / "build",
        )
    assert len(dropped_threads) == 1
    assert dropped_threads[0] != loop_thread


def _one_task_session(task_count: int = 1) -> MagicMock:
    """Build a mock sessionmaker returning *task_count* benchmark task rows."""
    rows = [
        SimpleNamespace(
            task_id=uuid4(),
            digest=f"sha256:{i:064x}",
            org="studio",
            name=f"task-{i}",
            title=f"Task {i}",
            summary=None,
            domain=None,
            category=None,
            difficulty=None,
            tags=None,
            app_slugs=None,
            declared_agent_timeout_sec=None,
            declared_mcp_servers=None,
            visibility=TaskVisibility.BENCHMARK,
            state=ReviewState.ACCEPTED,
            superseded_by_task_id=None,
            document=None,
            assigned=None,
            is_community_member=False,
            is_returned_fork=False,
        )
        for i in range(task_count)
    ]
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    dialect = postgresql.dialect()

    async def execute(statement: object) -> MagicMock | None:
        if not isinstance(statement, sa.Select):
            return None
        sql = str(statement.compile(dialect=dialect))
        res = MagicMock()
        if "FROM search_v2_revisions" in sql:
            res.one.return_value = (1, 1)
        else:
            res.all.return_value = []
        return res

    session.execute.side_effect = execute
    session.stream.return_value = _FakePartitionStream(rows)
    return MagicMock(return_value=session)


@pytest.mark.timeout(2, func_only=True)
async def test_streaming_publish_releases_writer_off_loop_on_cancelled_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling during open still drops the writer off-loop before _remove_pair."""
    loop_thread = threading.get_ident()
    events: list[tuple[str, int]] = []
    entered = threading.Event()
    release = threading.Event()

    class _Writer:
        def __del__(self) -> None:
            events.append(("drop", threading.get_ident()))

    def slow_open(path: Path, _schema: tantivy.Schema) -> _Writer:
        path.mkdir(parents=True)
        entered.set()
        release.wait(timeout=1.5)
        return _Writer()

    real_remove = build._remove_pair

    def tracked_remove(path: Path) -> None:
        events.append(("remove", threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(build, "_open_writer", slow_open)
    monkeypatch.setattr(build, "_remove_pair", tracked_remove)

    task = asyncio.create_task(
        build.publish_search_v2_index(
            _one_task_session(), LocalFileStorage(tmp_path / "cas"), tmp_path / "build"
        )
    )
    while not entered.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [name for name, _ in events] == ["drop", "remove"]
    assert events[0][1] != loop_thread


@pytest.mark.timeout(2, func_only=True)
async def test_streaming_publish_releases_writer_off_loop_on_batch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error inside add_document drops the writer off-loop before _remove_pair."""
    loop_thread = threading.get_ident()
    events: list[tuple[str, int]] = []

    class _Writer:
        def __del__(self) -> None:
            events.append(("drop", threading.get_ident()))

    def _fail_add(_doc: object) -> None:
        raise RuntimeError("disk full in add_document")

    def open_writer(path: Path, _schema: tantivy.Schema) -> _Writer:
        path.mkdir(parents=True)
        writer = _Writer()
        # Plain function attribute matches PyO3 C-extension frame (no bound self).
        writer.add_document = _fail_add  # type: ignore[attr-defined]
        return writer

    real_remove = build._remove_pair

    def tracked_remove(path: Path) -> None:
        events.append(("remove", threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(build, "_open_writer", open_writer)
    monkeypatch.setattr(build, "_remove_pair", tracked_remove)

    with pytest.raises(RuntimeError, match="disk full in add_document"):
        await build.publish_search_v2_index(
            _one_task_session(), LocalFileStorage(tmp_path / "cas"), tmp_path / "build"
        )

    assert [name for name, _ in events] == ["drop", "remove"]
    assert events[0][1] != loop_thread


@pytest.mark.timeout(2, func_only=True)
async def test_streaming_publish_releases_writer_off_loop_on_cancelled_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling mid-batch drops the writer off-loop before _remove_pair."""
    loop_thread = threading.get_ident()
    events: list[tuple[str, int]] = []
    entered = threading.Event()
    release = threading.Event()

    class _Writer:
        def add_document(self, _doc: object) -> None:
            entered.set()
            release.wait(timeout=1.5)

        def __del__(self) -> None:
            events.append(("drop", threading.get_ident()))

    def open_writer(path: Path, _schema: tantivy.Schema) -> _Writer:
        path.mkdir(parents=True)
        return _Writer()

    real_remove = build._remove_pair

    def tracked_remove(path: Path) -> None:
        events.append(("remove", threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(build, "_open_writer", open_writer)
    monkeypatch.setattr(build, "_remove_pair", tracked_remove)

    task = asyncio.create_task(
        build.publish_search_v2_index(
            _one_task_session(), LocalFileStorage(tmp_path / "cas"), tmp_path / "build"
        )
    )
    while not entered.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [name for name, _ in events] == ["drop", "remove"]
    assert events[0][1] != loop_thread


@pytest.mark.timeout(2, func_only=True)
async def test_streaming_publish_releases_writer_off_loop_on_commit_error_and_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit error or cancellation drops the writer off-loop before _remove_pair."""
    loop_thread = threading.get_ident()
    real_remove = build._remove_pair

    # 1. Error inside commit()
    err_events: list[tuple[str, int]] = []

    class _ErrorCommitWriter:
        def add_document(self, _doc: object) -> None:
            pass

        def wait_merging_threads(self) -> None:
            pass

        def __del__(self) -> None:
            err_events.append(("drop", threading.get_ident()))

    def _fail_commit() -> None:
        raise RuntimeError("commit io error")

    def _open_error_commit_writer(
        path: Path, _schema: tantivy.Schema
    ) -> _ErrorCommitWriter:
        path.mkdir(parents=True)
        writer = _ErrorCommitWriter()
        # Plain function attribute matches PyO3 C-extension frame (no bound self).
        writer.commit = _fail_commit  # type: ignore[attr-defined]
        return writer

    def _remove_err(path: Path) -> None:
        err_events.append(("remove", threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(build, "_open_writer", _open_error_commit_writer)
    monkeypatch.setattr(build, "_remove_pair", _remove_err)

    with pytest.raises(RuntimeError, match="commit io error"):
        await build.publish_search_v2_index(
            _one_task_session(),
            LocalFileStorage(tmp_path / "cas1"),
            tmp_path / "build1",
        )
    assert [name for name, _ in err_events] == ["drop", "remove"]
    assert err_events[0][1] != loop_thread

    # 2. Cancellation during commit()
    cancel_events: list[tuple[str, int]] = []
    entered = threading.Event()
    release = threading.Event()

    class _SlowCommitWriter:
        def add_document(self, _doc: object) -> None:
            pass

        def commit(self) -> None:
            entered.set()
            release.wait(timeout=1.5)

        def wait_merging_threads(self) -> None:
            pass

        def __del__(self) -> None:
            cancel_events.append(("drop", threading.get_ident()))

    def _open_slow_commit_writer(
        path: Path, _schema: tantivy.Schema
    ) -> _SlowCommitWriter:
        path.mkdir(parents=True)
        return _SlowCommitWriter()

    def _remove_cancel(path: Path) -> None:
        cancel_events.append(("remove", threading.get_ident()))
        real_remove(path)

    monkeypatch.setattr(build, "_open_writer", _open_slow_commit_writer)
    monkeypatch.setattr(build, "_remove_pair", _remove_cancel)

    task = asyncio.create_task(
        build.publish_search_v2_index(
            _one_task_session(),
            LocalFileStorage(tmp_path / "cas2"),
            tmp_path / "build2",
        )
    )
    while not entered.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [name for name, _ in cancel_events] == ["drop", "remove"]
    assert cancel_events[0][1] != loop_thread


async def test_streaming_publish_logs_commit_ms_separately_from_benchmark_and_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """commit_ms covers only task_writer.commit(), not benchmark write or byte scan."""
    clock = [100.0]
    monkeypatch.setattr(build.time, "monotonic", lambda: clock[0])

    orig_commit = build._OffLoopTaskWriter.commit
    orig_write_bench = build._write_benchmark_index
    orig_unpacked = build._unpacked_bytes
    orig_store = build._store_pair_and_manifest

    async def timed_commit(self: build._OffLoopTaskWriter) -> None:
        clock[0] += 0.25
        await orig_commit(self)

    def timed_write_bench(*args: Any, **kwargs: Any) -> None:
        clock[0] += 0.5
        orig_write_bench(*args, **kwargs)

    def timed_unpacked(target: Path) -> int:
        clock[0] += 0.25
        return orig_unpacked(target)

    async def timed_store(
        *args: Any, **kwargs: Any
    ) -> tuple[build.SearchV2Manifest, str]:
        clock[0] += 0.125
        return await orig_store(*args, **kwargs)

    monkeypatch.setattr(build._OffLoopTaskWriter, "commit", timed_commit)
    monkeypatch.setattr(build, "_write_benchmark_index", timed_write_bench)
    monkeypatch.setattr(build, "_unpacked_bytes", timed_unpacked)
    monkeypatch.setattr(build, "_store_pair_and_manifest", timed_store)

    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    dialect = postgresql.dialect()

    async def execute(statement: object) -> MagicMock | None:
        if not isinstance(statement, sa.Select):
            return None
        sql = str(statement.compile(dialect=dialect))
        if "FROM search_v2_revisions" in sql:
            res = MagicMock()
            res.one.return_value = (1, 1)
            return res
        res = MagicMock()
        res.all.return_value = []
        return res

    session.execute.side_effect = execute
    session.stream.return_value = _FakePartitionStream([])

    with caplog.at_level("INFO", logger=build.logger.name):
        await build.publish_search_v2_index(
            MagicMock(return_value=session),
            LocalFileStorage(tmp_path / "cas"),
            tmp_path / "build",
        )

    messages = [
        record.getMessage()
        for record in caplog.records
        if "search v2 index published:" in record.getMessage()
    ]
    assert len(messages) == 1
    msg = messages[0]
    assert "commit_ms=250 " in msg, msg
    assert "benchmark_ms=500 " in msg, msg
    assert "upload_ms=125 " in msg, msg
    assert "total_ms=1125" in msg, msg
