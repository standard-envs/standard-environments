"""Publication schema, selection and event delivery for Search v2."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file
from selected_reads_support import selected_rows
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy

from ge_api.db.tables import Base, SearchV2IndexVersion
from ge_api.services import catalog_search
from ge_api.services import search_v2_build as build
from ge_api.services import search_v2_sync as sync
from ge_api.services.live_changes import readable_subjects
from ge_api.services.search_v2_projection import SearchV2Snapshot
from ge_api.services.search_v2_reader import SearchV2Holder, SearchV2Unavailable
from ge_api.services.search_v2_revisions import SearchV2Revisions
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_api.testing import API_ROOT
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.config import TemporalSettings
from ge_core.ports.identity import Principal, Role


def _migration_sql(filename: str, direction: str) -> str:
    """Render one revision under the deployed PostgreSQL naming convention."""
    migration = load_python_file(str(API_ROOT / "migrations/versions"), filename)
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": output,
            "target_metadata": Base.metadata,
        },
    )
    with Operations.context(context):
        getattr(migration, direction)()
    return " ".join(output.getvalue().split())


_PUBLICATION = "20261229_search_v2_index_versions.py"


def _handler(sql: str, table: str) -> str:
    """Isolate one installed trigger function from offline DDL."""
    header = f"FUNCTION search_v2_{table}() RETURNS trigger"
    assert header in sql
    return sql.split(header)[1].split("$$;")[0]


def test_private_writes_invalidate_live_reads_without_rebuilding() -> None:
    """Check publication transitions and restore the old triggers on rollback."""
    original = _migration_sql("20261229_search_v2_revisions.py", "upgrade")
    up = _migration_sql(_PUBLICATION, "upgrade")
    down = _migration_sql(_PUBLICATION, "downgrade")
    live = (
        "visibility = 'public' AND archived_at IS NULL AND deletion_started_at IS NULL"
    )
    for table in (
        "custom_benchmarks",
        "custom_benchmark_tasks",
        "tasks",
        "task_metadata_documents",
        "task_taxonomy_assignments",
    ):
        body = _handler(up, table)
        assert _handler(down, table) == _handler(original, table)
        update, rest = body.split("ELSIF TG_OP = 'INSERT'")
        insert, rest = rest.split("ELSIF TG_OP = 'DELETE'")
        delete = rest.split("ELSE")[0]
        for event, rows in ((insert, "new_rows"), (delete, "old_rows")):
            content_check, access_check = event.split("access_changed :=")
            assert (
                f"content_changed := EXISTS (SELECT 1 FROM {rows} WHERE"
                in content_check
            )
            assert live in content_check
            if table in {"tasks", "custom_benchmarks", "custom_benchmark_tasks"}:
                assert f"EXISTS (SELECT 1 FROM {rows});" in access_check
            else:
                assert f"EXISTS (SELECT 1 FROM {rows} WHERE NOT" in access_check
        content, access = update.split("access_changed :=")
        for rows in ("old_rows", "new_rows"):
            assert f"FROM {rows} WHERE" in content
            assert f"FROM {rows}" in access
        if table == "tasks":
            assert "title" in access and "WHERE NOT" in access
        assert content.count("EXCEPT ALL") == 2
        assert "search_v2_advance(content_changed, access_changed)" in body
        for event in (content, insert, delete):
            assert live in event
            if table != "custom_benchmarks":
                assert "FROM custom_benchmarks" in event
            if table in {
                "tasks",
                "task_metadata_documents",
                "task_taxonomy_assignments",
            }:
                assert "visibility = 'benchmark'" in event
                assert "generated_origin IS DISTINCT FROM 'unapproved'" in event
                assert "FROM custom_benchmark_tasks" in event


def test_runtime_inputs_refresh_live_reads_without_build_debt() -> None:
    """Keep private submissions, trial evidence and retry changes out of builds."""
    up = _migration_sql(_PUBLICATION, "upgrade")
    for table, fields in {
        "job_submissions": "job_id status retry_of_job_id retry_of_trial_id purged_at",
        "trials": "trial_id job_id task_id owner_only n_output_tokens harbor_payload",
        "trial_outcomes": "ge.v2_outcome_xid pg_current_xact_id",
        "run_group_attempt_executions": "job_id attempt_number predecessor_job_id",
        "run_group_attempt_current_executions": "job_id",
        "trial_metric_values": (
            "trial_id metric_key complete value agent_execution_seconds wall_seconds"
        ),
        "run_list_keys": "job_id key audience:public audience:signed_in bench:open",
        "task_run_returns": "fork_task_id parent_task_id",
    }.items():
        body = _handler(up, table)
        assert "search_v2_advance(true" not in body
        assert "content_changed := false" in body or table == "trial_outcomes"
        assert body.count("search_v2_advance(false, true)") >= 3
        assert all(field in body for field in fields.split()), table
        if table == "trial_outcomes":
            assert body.count("search_v2_advance(false, true)") == 4
            assert "IS DISTINCT FROM pg_current_xact_id()::text" in body
            assert "set_config('ge.v2_outcome_xid'" in body
        else:
            assert "EXCEPT ALL" in body


def test_shared_publications_and_metrics_exclude_private_evidence() -> None:
    """Restrict content to current publications, anonymous pins and public rollups."""
    up = _migration_sql(_PUBLICATION, "upgrade")
    current = "ORDER BY name, created_at DESC, dataset_id DESC"
    for table in ("datasets", "canonical_dataset_tasks"):
        body = _handler(up, table)
        assert body.count(current) >= 6
        if table == "canonical_dataset_tasks":
            assert "(task_id, task_digest)" in body
            assert "visibility = 'benchmark'" in body
    publication = _handler(up, "canonical_dataset_publications")
    assert "public_scored_run_count" in publication
    assert "signed_in_scored_run_count" in publication
    assert "NOT EXISTS" in publication and "created_at" in publication
    assert "search_v2_advance" not in _handler(up, "task_taxonomy_registry_terms")
    score = _handler(up, "score_changed")
    assert "public_score_snapshots" not in score
    for table in ("task_search_metrics", "benchmark_search_metrics"):
        branch = score.split(f"TG_TABLE_NAME = '{table}' THEN")[1].split(
            "ELSIF TG_TABLE_NAME"
        )[0]
        assert branch.count("audience = 'public'") >= 6
        assert "updated_at" not in branch
        for column in (
            "source",
            "model_count",
            "strongest_score",
            "weakest_score",
            "mean_score",
            "difficulty_band",
            "typical_runtime_sec",
        ):
            assert column in branch
        assert branch.count("EXCEPT ALL") == 4
        if table == "task_search_metrics":
            assert "(task_id, digest)" in branch and "custom_benchmarks" in branch
        else:
            assert current in branch
            assert "scored_task_count" in branch and "total_task_count" in branch
    assert "ELSE RETURN NULL;" in score


def test_catalog_scope_checks_wait_for_snapshot_capture() -> None:
    """Order scope checks against publication without locking live evidence."""
    up = _migration_sql(_PUBLICATION, "upgrade")
    lock = "LOCK TABLE search_v2_index_versions IN ROW EXCLUSIVE MODE;"
    for table in (
        "datasets",
        "canonical_dataset_publications",
        "canonical_dataset_tasks",
        "tasks",
        "task_metadata_documents",
        "task_taxonomy_assignments",
        "custom_benchmarks",
        "custom_benchmark_tasks",
    ):
        assert f"BEGIN {lock} IF TG_OP" in _handler(up, table), table
    score = _handler(up, "score_changed")
    for table in ("task_search_metrics", "benchmark_search_metrics"):
        assert f"TG_TABLE_NAME = '{table}' THEN {lock} IF TG_OP" in score
    assert up.count("LOCK TABLE") == 10
    assert "LOCK TABLE" not in _migration_sql(_PUBLICATION, "downgrade")


def test_publication_downgrade_restores_every_revision_handler() -> None:
    """Account for every installed input including unchanged permission triggers."""
    original = _migration_sql("20261229_search_v2_revisions.py", "upgrade")
    scores = _migration_sql("20261229_public_score_storage.py", "upgrade")
    up = _migration_sql(_PUBLICATION, "upgrade")
    down = _migration_sql(_PUBLICATION, "downgrade")
    inputs = re.findall(r"AFTER INSERT ON (\w+) REFERENCING", original)
    assert len(inputs) == 22
    bindings = re.findall(
        r"AFTER (\w+) ON (\w+) [^;]*EXECUTE FUNCTION search_v2_score_changed",
        scores,
    )
    assert set(bindings) == {
        (event, table)
        for event in ("INSERT", "DELETE", "UPDATE", "TRUNCATE")
        for table in (
            "task_public_score_snapshots",
            "benchmark_public_score_snapshots",
            "task_search_metrics",
            "benchmark_search_metrics",
        )
    }
    for table in inputs:
        if table in {
            "task_shares",
            "custom_benchmark_shares",
            "organizations",
            "organization_members",
            "users",
        }:
            assert f"FUNCTION search_v2_{table}()" not in up
            assert "search_v2_advance(false, true)" in _handler(original, table)
        else:
            assert _handler(up, table) != _handler(original, table)
            assert _handler(down, table) == _handler(original, table)
    assert _handler(down, "score_changed") == _handler(scores, "score_changed")


def test_publication_schema_and_downgrade() -> None:
    """The migration and mapping must store the complete pair apart from v1."""
    name = "search_v2_index_versions"
    assert name in Base.metadata.tables
    table = Base.metadata.tables[name]
    dialect = postgresql.dialect()
    assert table.primary_key.columns.keys() == ["manifest_digest"]
    assert not table.foreign_keys
    assert not any(column.nullable for column in table.columns)
    assert {c.name: c.type.compile(dialect=dialect) for c in table.columns} == {
        "manifest_digest": "TEXT",
        "artifact_digest": "TEXT",
        "schema_version": "INTEGER",
        "normalizer_version": "INTEGER",
        "taxonomy_version": "TEXT",
        "content_generation": "BIGINT",
        "access_generation": "BIGINT",
        "benchmark_count": "INTEGER",
        "task_count": "INTEGER",
        "membership_count": "INTEGER",
        "unpacked_bytes": "BIGINT",
        "built_at": "TIMESTAMP WITH TIME ZONE",
    }
    (index,) = table.indexes
    assert index.columns.keys() == [
        "schema_version",
        "normalizer_version",
        "taxonomy_version",
        "content_generation",
        "built_at",
        "manifest_digest",
    ]
    ddl = _migration_sql(_PUBLICATION, "upgrade") + _migration_sql(
        _PUBLICATION, "downgrade"
    )
    for statement in (
        sa.schema.CreateTable(table),
        sa.schema.CreateIndex(index),
        sa.schema.DropTable(table),
    ):
        assert " ".join(str(statement.compile(dialect=dialect)).split()) + ";" in ddl
    assert "catalog_search_indexes" not in ddl


async def test_search_subscribers_hear_no_resource_identifiers() -> None:
    """A subscriber can ask for a refresh hint without naming a task or viewer."""
    heard = await readable_subjects(
        Mock(spec=AsyncSession),
        Principal(user_id="alice", role=Role.CONTRIBUTOR),
        ["search_v2", "search_v2:bob"],
    )
    assert heard == {"search_v2"}


def _session(rows: list[SearchV2IndexVersion], content: int = 5) -> MagicMock:
    """Evaluate the real selection against stored rows and return live revision sums."""
    session = MagicMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.execute.return_value = Mock()
    session.execute.return_value.one.return_value = (content, 12)

    def latest(statement: sa.Select) -> SearchV2IndexVersion | None:
        """Apply the query's predicates, ordering and limit together."""
        found = selected_rows(statement, rows)
        assert len(found) <= 1
        return found[0][0] if found else None

    session.scalar.side_effect = latest
    return session


async def test_latest_compatible_and_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Late finishes and newer incompatible builds cannot displace the current pair."""
    taxonomy = build._taxonomy_version()

    def row(
        key: str, generation: int, day: int, **changes: object
    ) -> SearchV2IndexVersion:
        """One publication with an earlier access revision than the live catalog."""
        return SearchV2IndexVersion(
            manifest_digest="sha256:" + key * 64,
            artifact_digest="sha256:" + "0" * 64,
            schema_version=changes.get(
                "schema_version", build.SEARCH_V2_SCHEMA_VERSION
            ),
            normalizer_version=changes.get(
                "normalizer_version", build.SEARCH_V2_NORMALIZER_VERSION
            ),
            taxonomy_version=changes.get("taxonomy_version", taxonomy),
            content_generation=generation,
            access_generation=8,
            benchmark_count=0,
            task_count=0,
            membership_count=0,
            unpacked_bytes=1024,
            built_at=datetime(2026, 12, day, tzinfo=UTC),
        )

    winner = row("b", 5, 2)
    rows = [
        row("a", 5, 2),
        row("c", 5, 1),
        row("d", 4, 3),
        row("e", 6, 4, schema_version=0),
        row("f", 7, 4, normalizer_version=0),
        row("1", 8, 4, taxonomy_version="sha256:" + "2" * 64),
        winner,
    ]
    session = _session(rows)
    assert await sync.latest_compatible_search_v2_manifest(session) is winner
    assert not await sync.search_v2_build_owed(session)
    assert await sync.search_v2_build_owed(_session(rows, content=6))
    registry = build.TAXONOMY_REGISTRY
    first, *rest = registry.terms
    edited = replace(registry, terms=(replace(first, label="Renamed"), *rest))
    monkeypatch.setattr(build, "TAXONOMY_REGISTRY", edited)
    assert await sync.latest_compatible_search_v2_manifest(session) is None
    assert await sync.search_v2_build_owed(session)


async def test_announce_only_a_stored_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Publish the manifest address and metadata together after the CAS succeeds."""
    storage = LocalFileStorage(tmp_path / "cas")
    manifest, digest = await build.store_search_v2_snapshot(
        SearchV2Snapshot((), (), ()), SearchV2Revisions(5, 8), storage, tmp_path
    )
    upload = AsyncMock(side_effect=[OSError("upload failed"), (manifest, digest)])
    monkeypatch.setattr(build, "publish_search_v2_index", upload)
    sessions = MagicMock()
    transaction = sessions.begin.return_value
    session = transaction.__aenter__.return_value
    with pytest.raises(OSError, match="upload failed"):
        await sync.publish_and_announce(sessions, storage, tmp_path)
    assert not transaction.__aenter__.called
    await sync.publish_and_announce(sessions, storage, tmp_path)
    statements = [call.args[0] for call in session.execute.await_args_list]
    assert len(statements) == 2
    insert, notice = statements
    assert insert.table.name == "search_v2_index_versions"
    compiled = insert.compile(dialect=postgresql.dialect())
    assert compiled.params == dict(manifest.model_dump(), manifest_digest=digest)
    assert "ON CONFLICT DO NOTHING" in str(compiled)
    function = notice.selected_columns[0]
    assert function.name == "pg_notify"
    assert [arg.value for arg in function.clauses] == ["search_v2_index_ready", digest]


async def _settle(coordinator: sync.SearchV2Coordinator) -> None:
    """Join the passes already started, including a request the check queued."""
    for work in (coordinator._loader, coordinator._checker, coordinator._asker):
        if work._task is not None:
            await work._task


@pytest.mark.timeout(2, func_only=True)
async def test_empty_start_ready_access_and_reconnect(tmp_path: Path) -> None:
    """Recover missed publications and changes without rebuilding on access."""
    rows: list[SearchV2IndexVersion] = []
    session = _session(rows)
    storage = LocalFileStorage(tmp_path / "cas")
    holder = SearchV2Holder(storage, tmp_path / "reader")
    asks = AsyncMock()
    seen: list[str] = []

    def invalidate() -> None:
        """Record the generation available to a subscriber at the wake."""
        seen.append(holder.current().manifest_digest)

    coordinator = sync.SearchV2Coordinator(
        MagicMock(return_value=session), holder, asks, invalidate
    )

    async def publish(content: int) -> str:
        """Make a pair selectable without delivering any notification."""
        manifest, digest = await build.store_search_v2_snapshot(
            SearchV2Snapshot((), (), ()),
            SearchV2Revisions(content, 12),
            storage,
            tmp_path,
        )
        rows.append(
            SearchV2IndexVersion(**manifest.model_dump(), manifest_digest=digest)
        )
        return digest

    try:
        coordinator.resync()
        await _settle(coordinator)
        assert asks.await_count == 0
        with pytest.raises(SearchV2Unavailable):
            holder.current()
        first = await publish(5)
        coordinator.receive_ready(None, 1, sync.READY_CHANNEL, "stale")
        await _settle(coordinator)
        assert seen == [first]
        binding = (await holder.current().read_revision(session)).binding
        session.execute.return_value.one.return_value = (5, 13)
        coordinator.receive_access(None, 1, "search_v2_access_changed", "")
        await _settle(coordinator)
        assert seen == [first, first]
        assert not (await holder.current().read_revision(session)).accepts(binding)
        coordinator.resync()
        await _settle(coordinator)
        assert asks.await_count == 0
        assert seen == [first, first]
        second = await publish(6)
        session.execute.return_value.one.return_value = (7, 13)
        coordinator.resync()
        await _settle(coordinator)
        assert seen == [first, first, second]
        assert asks.await_count == 0
    finally:
        await coordinator.close()
    with pytest.raises(SearchV2Unavailable):
        holder.current()


@pytest.mark.timeout(2, func_only=True)
async def test_changed_notice_does_not_request_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Content notices leave the paused Search v2 builder idle."""
    monkeypatch.setattr(catalog_search, "_RETRY_DELAYS", (0.0,))
    ask = AsyncMock()
    coordinator = sync.SearchV2Coordinator(
        MagicMock(), Mock(spec=SearchV2Holder), ask, Mock()
    )
    try:
        for _ in range(3):
            coordinator.receive_changed(None, 1, "search_v2_content_changed", "")
        await _settle(coordinator)
        assert ask.await_count == 0
    finally:
        await coordinator.close()


@pytest.mark.timeout(2, func_only=True)
async def test_enabled_builds_ask_on_missing_pair_and_content_only() -> None:
    """A reconnect recovers missed changes while access and ready stay independent."""
    ask, invalidate = AsyncMock(), Mock()
    holder = Mock(spec=SearchV2Holder)
    session = _session([])
    coordinator = sync.SearchV2Coordinator(
        MagicMock(return_value=session), holder, ask, invalidate, build_enabled=True
    )
    try:
        coordinator.resync()
        await _settle(coordinator)
        assert ask.await_count == 1
        coordinator.receive_access(None, 1, "search_v2_access_changed", "")
        coordinator.receive_ready(None, 1, sync.READY_CHANNEL, "out-of-order")
        await _settle(coordinator)
        assert ask.await_count == 1
        invalidate.assert_called_once_with()
        coordinator.receive_changed(None, 1, "search_v2_content_changed", "")
        await _settle(coordinator)
        assert ask.await_count == 2
    finally:
        await coordinator.close()


async def test_build_signal_is_isolated_from_v1_and_other_deployments() -> None:
    """A second deployment in this namespace must never signal the first or v1."""
    for deployment in ("prod", "dev"):
        settings = TemporalSettings().for_deployment(deployment)
        client = Mock(spec=Client)
        await TemporalDatasetWorkflowClient(
            settings, client=client
        ).start_search_v2_build()
        client.start_workflow.assert_awaited_once_with(
            "SearchV2IndexWorkflow",
            id=f"search-v2/catalog-search-index.{deployment}",
            task_queue=settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )
