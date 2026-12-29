"""Exercise Search v2 publication on synthetic projections and a local CAS."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import tantivy
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.services import search_v2_build as build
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
    assert build.SEARCH_V2_SCHEMA_VERSION == 2
    assert manifest.schema_version == 2
    old_schema = manifest.model_copy(update={"schema_version": 1})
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
    tmp_path: Path,
) -> None:
    """Read revisions with the publication and release the snapshot before upload."""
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
    results = iter([counters, publications, empty, empty, empty])
    transaction = session.begin.return_value

    async def execute(statement: object) -> MagicMock | None:
        """Reject either read outside the original transaction."""
        assert transaction.__aenter__.await_count == 1
        assert not transaction.__aexit__.await_count
        if isinstance(statement, sa.Select):
            return next(results)
        return None

    class Storage(LocalFileStorage):
        """Observe the transaction boundary at the external write."""

        async def put_dir(self, source: Path, **kwargs: object) -> StoredObject:
            """Require the snapshot to be released before the archive is stored."""
            assert transaction.__aexit__.await_count == 1
            return await super().put_dir(source)

    session.execute.side_effect = execute
    storage = Storage(tmp_path / "cas")
    manifest, _ = await build.publish_search_v2_index(
        factory, storage, tmp_path / "build"
    )
    assert manifest.benchmark_count == 1
    assert manifest.task_count == manifest.membership_count == 0
    assert (manifest.content_generation, manifest.access_generation) == (73, 9)
    assert factory.call_count == session.begin.call_count == 1
    assert "REPEATABLE READ READ ONLY" in str(
        session.execute.await_args_list[0].args[0]
    )
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert str(statements[1]) == "SAVEPOINT search_v2_snapshot"
    assert str(statements[2]) == "LOCK TABLE search_v2_index_versions IN SHARE MODE"
    assert "FROM search_v2_revisions" in str(statements[3])
    assert str(statements[4]) == "ROLLBACK TO SAVEPOINT search_v2_snapshot"
    assert str(statements[5]) == "RELEASE SAVEPOINT search_v2_snapshot"
    publications_query, tasks_query, members_query, bench_metrics_query = statements[6:]
    signed_in = publications_query.selected_columns.signed_in_scored_run_count
    assert signed_in.table is not None
    assert signed_in.table.name == "canonical_dataset_publications"
    dialect = postgresql.dialect()
    task_filter = str(tasks_query.whereclause.compile(dialect=dialect))
    assert "custom_benchmark_tasks" in task_filter
    assert "tasks.visibility" in task_filter
    assert "task_shares" not in task_filter
    assert "custom_benchmark_tasks" in str(
        tasks_query.selected_columns.is_community_member.compile(dialect=dialect)
    )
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
