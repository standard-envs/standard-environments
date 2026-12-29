"""Unit tests for Search v2 field projection, normalization, and snapshot loaders."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import search_v2_projection as projection
from ge_api.services.run_visibility import account_run_keys, audience_keys
from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    AppFacetEntry,
    AppSlugSource,
    BenchmarkEmpiricalMetrics,
    BenchmarkMembershipEdge,
    FieldProvenance,
    FieldRole,
    SearchFieldRegistry,
    SearchFieldSpec,
    SearchSurface,
    TaskEmpiricalMetrics,
    VisibilityScope,
    current_benchmark_snapshot_query,
    current_membership_snapshot_query,
    empirical_metric_audience,
    extract_benchmark_basename,
    extract_named_mcps,
    load_benchmark_search_metrics_for_audience,
    load_search_v2_snapshot,
    load_task_search_metrics_for_audience,
    matches_embedded_term,
    normalize_search_text,
    parse_assigned_taxonomy,
    parse_search_query,
    project_benchmark_doc,
    project_membership_edge,
    project_task_doc,
    resolve_task_taxonomy,
    task_snapshot_query,
    tokenize_search_text,
)
from ge_api.services.task_run_times import RunTimes, task_run_times
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TaxonomyAxis


def _compile_pg(stmt: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL dialect for inspection."""
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _task_row(**overrides: object) -> SimpleNamespace:
    """Build a synthetic task row matching the columns read by projection."""
    defaults: dict[str, object] = {
        "task_id": uuid4(),
        "digest": "sha256:" + "a" * 64,
        "org": "acme",
        "name": "slack-triage-task",
        "title": "Triage Slack alerts",
        "summary": "Author summary from task.toml.",
        "domain": None,
        "category": None,
        "difficulty": "medium",
        "tags": ["ops", "alerts"],
        "app_slugs": ["slack"],
        "declared_agent_timeout_sec": 600.0,
        "declared_mcp_servers": 2,
        "visibility": TaskVisibility.BENCHMARK,
        "superseded_by_task_id": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_normalize_and_parse_query_align_separators_and_basename() -> None:
    """Separator normalization and query parsing agree and preserve basenames."""
    assert (
        normalize_search_text("google sheets")
        == normalize_search_text("GOOGLE_SHEETS")
        == "google sheets"
    )
    assert tokenize_search_text("acme/Terminal-Bench_v2\x00test") == (
        "acme",
        "terminal",
        "bench",
        "v2",
        "test",
    )

    parsed = parse_search_query("  GOOGLE_SHEETS  google-sheets ")
    assert parsed.normalized == "google sheets google sheets"
    assert parsed.tokens == ("google", "sheets", "google", "sheets")
    assert parsed.unique_tokens == ("google", "sheets")
    assert not parsed.is_empty
    assert parse_search_query("  ---___  ").is_empty

    basename = extract_benchmark_basename("acme/Terminal-Bench_v2", "acme")
    assert basename == "Terminal-Bench_v2"
    assert normalize_search_text(basename) == "terminal bench v2"
    assert extract_benchmark_basename("org-one/sub/eval-suite", "org-one") == (
        "sub/eval-suite"
    )
    assert extract_benchmark_basename("plain-suite") == "plain-suite"


def test_parse_search_query_resolves_controlled_subjects_from_registry() -> None:
    """Controlled taxonomy subject queries map directly from `TAXONOMY_REGISTRY`."""
    assert parse_search_query("finance").matched_taxonomy_terms == (
        (TaxonomyAxis.DOMAIN, "finance_accounting"),
    )
    assert parse_search_query("robotics").matched_taxonomy_terms == (
        (TaxonomyAxis.DOMAIN, "robotics"),
    )
    assert parse_search_query("Tool & API Use").matched_taxonomy_terms == (
        (TaxonomyAxis.CAPABILITY, "tool_api_use"),
    )
    assert parse_search_query("data analysis modeling").matched_taxonomy_terms == (
        (TaxonomyAxis.CAPABILITY, "data_analysis_modeling"),
    )
    assert parse_search_query("slack").matched_taxonomy_terms == ()


def test_embedded_mentions_in_broad_text_stay_separate_from_exact_facets() -> None:
    """Embedded identifier mentions match broad text without mutating exact facets."""
    task = _task_row(
        name="pyslack_notifier",
        title="Notify team via SlackBot",
        app_slugs=["google_sheets"],
        tags=["chat_ops"],
    )
    doc = project_task_doc(
        task,
        metadata_document={
            "judgment": {
                "summary": "Uses a helper client.",
                "keywords": ["workflow_alert"],
                "software": ["slackclient", "pandas"],
            }
        },
    )

    tokens = doc.broad_search_tokens()
    assert matches_embedded_term(tokens, "slack")
    assert matches_embedded_term(tokens, "GOOGLE_SHEETS")
    assert not matches_embedded_term(tokens, "jira")

    facets = doc.projected_facet_values()
    assert facets["apps"] == ("google_sheets",)
    assert "slack" not in facets["apps"]
    assert "slackclient" not in facets["apps"]


def test_app_provenance_excludes_inferred_software_from_app_facets() -> None:
    """`apps` holds exact `tasks.app_slugs` with source; software is text-only."""
    task = _task_row(app_slugs=["slack", " google_sheets ", "slack", ""])
    doc = project_task_doc(
        task,
        metadata_document={
            "judgment": {
                "software": ["slack", "excel", "python"],
                "keywords": ["reporting"],
            }
        },
        app_source=AppSlugSource.TASK_TOML_APP_SLUGS,
    )

    assert doc.apps == ("slack", "google_sheets")
    assert doc.app_sources == (
        AppFacetEntry(slug="slack", source=AppSlugSource.TASK_TOML_APP_SLUGS),
        AppFacetEntry(slug="google_sheets", source=AppSlugSource.TASK_TOML_APP_SLUGS),
    )
    assert doc.software == ("slack", "excel", "python")
    assert doc.projected_facet_values()["apps"] == ("slack", "google_sheets")
    assert "excel" in doc.projected_text_fields()["software"]
    assert "excel" not in doc.projected_facet_values()["apps"]


def test_named_mcps_stay_separate_from_declared_mcp_count_and_apps() -> None:
    """Named MCPs read only `$.mcp.servers[*].name` and never synthesize from count."""
    count_only_task = _task_row(app_slugs=["slack"], declared_mcp_servers=4)
    count_only_doc = project_task_doc(
        count_only_task,
        metadata_document={"mcp": {"count": 4, "hints": ["slack-like"]}},
    )
    assert count_only_doc.mcps == ()
    assert count_only_doc.declared_mcp_server_count == 4
    assert count_only_doc.projected_facet_values()["mcps"] == ()
    assert "slack like" in count_only_doc.projected_text_fields()["metadata_text"]

    named_doc = project_task_doc(
        count_only_task,
        metadata_document={
            "mcp": {
                "servers": [
                    {"name": "sheets_server"},
                    {"name": " slack "},
                    {"name": "sheets_server"},
                    {"name": ""},
                    {"not_name": "ignored"},
                    "bad-entry",
                ]
            }
        },
    )
    assert named_doc.mcps == ("sheets_server", "slack")
    assert named_doc.projected_facet_values()["mcps"] == ("sheets_server", "slack")
    assert extract_named_mcps({"mcp": "malformed"}) == ()
    assert extract_named_mcps(None) == ()


def test_project_task_keeps_organization_and_distinct_skills_and_hints() -> None:
    """Keep the exact organization and searchable evidence in separate fields."""
    doc = project_task_doc(
        _task_row(org="Example_Team"),
        metadata_document={
            "judgment": {"skills": ["Report_Writing"], "deliverable": "Memo"},
            "mcp": {"hints": ["Contact-List"]},
        },
    )
    registered = SEARCH_V2_FIELD_REGISTRY.names_for(SearchSurface.TASK)
    assert {"organization", "skills", "mcp_hints"} <= set(registered)
    assert doc.organization == "Example_Team"
    text = doc.projected_text_fields()
    assert text["skills"] == "report writing"
    assert text["mcp_hints"] == "contact list"
    assert text["metadata_text"] == "report writing memo contact list"
    assert not doc.mcps


def test_summary_keeps_supplied_and_generated_text_distinct() -> None:
    """Supplied `tasks.summary` and `judgment.summary` stay distinct fields."""
    doc = project_task_doc(
        _task_row(summary="Author supplied summary."),
        metadata_document={
            "judgment": {"summary": "LLM generated task overview."},
        },
    )

    assert doc.summary == "Author supplied summary."
    assert doc.generated_summary == "LLM generated task overview."
    text_fields = doc.projected_text_fields()
    assert text_fields["summary"] == "author supplied summary"
    assert text_fields["generated_summary"] == "llm generated task overview"


def test_taxonomy_prefers_controlled_and_falls_back_only_when_unassigned() -> None:
    """Legacy domain/category is consulted only on an axis with no assignment."""
    domains, caps, labels = resolve_task_taxonomy(
        {TaxonomyAxis.DOMAIN: ("finance_accounting",)},
        legacy_domain="engineering",
        legacy_category="Tool & API Use",
    )
    assert domains == ("finance_accounting",)
    assert caps == ("tool_api_use",)
    assert "Finance & Accounting" in labels
    assert "Tool & API Use" in labels
    assert "Engineering" not in labels

    unmatched_domains, unmatched_caps, unmatched_labels = resolve_task_taxonomy(
        None,
        legacy_domain="custom_vertical",
        legacy_category="   ",
    )
    assert unmatched_domains == ("custom_vertical",)
    assert unmatched_caps == ()
    assert unmatched_labels == ("custom_vertical",)


def test_observed_runtime_keeps_missing_as_none_and_separate_from_timeout() -> None:
    """Missing runtime stays `None` (never zero) and declared timeout stays separate."""
    missing_doc = project_task_doc(
        _task_row(declared_agent_timeout_sec=900.0),
        run_times=None,
    )
    assert missing_doc.observed_runtime_seconds is None
    assert missing_doc.observed_runtime_timing is None
    assert missing_doc.observed_runtime_runs == 0
    assert missing_doc.declared_agent_timeout_sec == 900.0

    empty_runs_doc = project_task_doc(
        _task_row(declared_agent_timeout_sec=300.0),
        run_times=RunTimes(runs=0, median_seconds=0.0, timing="agent"),
    )
    assert empty_runs_doc.observed_runtime_seconds is None
    assert empty_runs_doc.observed_runtime_timing is None

    measured_doc = project_task_doc(
        _task_row(declared_agent_timeout_sec=900.0),
        run_times=RunTimes(
            runs=7,
            median_seconds=142.5,
            p90_seconds=210.0,
            timing="agent",
            lineage="acme/slack-triage-task",
        ),
    )
    assert measured_doc.observed_runtime_seconds == 142.5
    assert measured_doc.observed_runtime_timing == "agent"
    assert measured_doc.observed_runtime_lineage == "acme/slack-triage-task"
    assert measured_doc.observed_runtime_runs == 7
    assert measured_doc.declared_agent_timeout_sec == 900.0


def test_project_benchmark_doc_preserves_provenance_and_unknown_dates() -> None:
    """Benchmark projection preserves provenance, basename title, and unknown dates."""
    dataset_id = uuid4()
    published_at = datetime(2026, 6, 15, tzinfo=UTC)
    pub = SimpleNamespace(
        dataset_id=dataset_id,
        name="acme/Finance-Eval_v2",
        source_published_at=published_at,
        source_published_at_kind="upstream_release",
        source_published_at_source="https://example.org/releases/v2",
        signed_in_scored_run_count=42,
        public_scored_run_count=12,
    )
    dataset = SimpleNamespace(
        org="acme",
        description="Accounting and ledger tasks.",
    )

    doc = project_benchmark_doc(pub, dataset)
    assert doc.dataset_id == dataset_id
    assert doc.organization == "acme"
    assert doc.basename == "Finance-Eval_v2"
    assert doc.title == "Finance-Eval_v2"
    assert doc.normalized_basename() == "finance eval v2"
    assert doc.normalized_title() == "finance eval v2"
    assert doc.source_published_at == published_at
    assert doc.source_published_at_kind == "upstream_release"
    assert doc.source_published_at_source == "https://example.org/releases/v2"
    assert doc.signed_in_scored_run_count == 42
    assert doc.public_scored_run_count == 12
    assert doc.visibility_scope is VisibilityScope.PUBLIC_BENCHMARK

    unknown_date_pub = SimpleNamespace(
        dataset_id=uuid4(),
        name="acme/NoDate-Suite",
        org="acme",
        description=None,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
    )
    unknown_doc = project_benchmark_doc(unknown_date_pub)
    assert unknown_doc.source_published_at is None
    assert unknown_doc.source_published_at_kind is None
    assert unknown_doc.source_published_at_source is None


def test_membership_edge_and_sql_retain_pinned_superseded_versions() -> None:
    """Membership projection and SQL honor pinned `(task_id, digest)` if superseded."""
    dataset_id = uuid4()
    superseded_task = _task_row(superseded_by_task_id=uuid4())
    task_doc = project_task_doc(superseded_task)
    edge = project_membership_edge(
        dataset_id, superseded_task.task_id, superseded_task.digest, ordinal=3
    )

    assert task_doc.is_superseded is True
    assert task_doc.key == (superseded_task.task_id, superseded_task.digest)
    assert edge == BenchmarkMembershipEdge(
        dataset_id=dataset_id,
        task_id=superseded_task.task_id,
        digest=superseded_task.digest,
        ordinal=3,
    )
    assert edge.task_key == task_doc.key

    membership_sql = _compile_pg(current_membership_snapshot_query())
    assert "canonical_dataset_tasks.task_id" in membership_sql
    assert "canonical_dataset_tasks.task_digest" in membership_sql
    assert "DISTINCT ON (canonical_dataset_publications.name)" in membership_sql
    assert "superseded_by_task_id IS NULL" not in membership_sql


def test_snapshot_sql_reuses_access_and_exact_metadata_digest_join() -> None:
    """Snapshot SQL binds exact metadata digest and respects viewer visibility."""
    anon_bench_sql = _compile_pg(current_benchmark_snapshot_query(principal=None))
    assert "source_published_at_kind" in anon_bench_sql
    assert "source_published_at_source" in anon_bench_sql
    assert "canonical_dataset_publications.public_scored_run_count" in anon_bench_sql
    assert (
        "canonical_dataset_publications.signed_in_scored_run_count"
        not in anon_bench_sql
    )
    assert "DISTINCT ON (canonical_dataset_publications.name)" in anon_bench_sql

    viewer = Principal(user_id="user-1", role=Role.CONTRIBUTOR)
    signed_bench_sql = _compile_pg(current_benchmark_snapshot_query(principal=viewer))
    assert (
        "canonical_dataset_publications.signed_in_scored_run_count" in signed_bench_sql
    )

    anon_sql = _compile_pg(task_snapshot_query(principal=None))
    assert "tasks.visibility = 'benchmark'" in anon_sql
    assert "task_metadata_documents.digest = tasks.digest" in anon_sql
    assert "custom_benchmark_tasks" not in anon_sql

    viewer_sql = _compile_pg(task_snapshot_query(principal=viewer))
    assert "tasks.contributor_id = 'user-1'" in viewer_sql
    assert "custom_benchmark_tasks" in viewer_sql


def test_search_field_registry_enforces_invariants() -> None:
    """Canonical registry validates cleanly and rejects facet/text drift."""
    SEARCH_V2_FIELD_REGISTRY.validate()
    assert SEARCH_V2_FIELD_REGISTRY.by_name(SearchSurface.TASK, "apps") is not None
    assert SEARCH_V2_FIELD_REGISTRY.by_name(SearchSurface.TASK, "mcps") is not None
    assert (
        SEARCH_V2_FIELD_REGISTRY.by_name(SearchSurface.BENCHMARK, "basename")
        is not None
    )

    bad_facet = SearchFieldRegistry(
        fields=(
            SearchFieldSpec(
                name="apps",
                surface=SearchSurface.TASK,
                role=FieldRole.FACET,
                provenance=FieldProvenance.SUPPLIED,
                source="tasks.app_slugs",
                normalized=True,
            ),
        )
    )
    with pytest.raises(ValueError, match="facet field must not be normalized"):
        bad_facet.validate()


async def test_load_search_v2_snapshot_assembles_rows_and_run_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read-only snapshot loader projects benchmarks, tasks, edges, and run times."""
    dataset_id = uuid4()
    task_id = uuid4()
    digest = "sha256:" + "b" * 64
    bench_row = SimpleNamespace(
        dataset_id=dataset_id,
        name="acme/office-suite",
        org="acme",
        description="Office workflows.",
        source_published_at=datetime(2026, 5, 1, tzinfo=UTC),
        source_published_at_kind="paper_publication",
        source_published_at_source="https://example.org/paper",
        signed_in_scored_run_count=15,
        public_scored_run_count=5,
    )
    task_row = _task_row(
        task_id=task_id,
        digest=digest,
        superseded_by_task_id=uuid4(),
        assigned=["domain:business_operations"],
        document={
            "mcp": {"servers": [{"name": "sheets_server"}]},
            "judgment": {
                "summary": "Generated office summary.",
                "keywords": ["spreadsheet"],
                "software": ["libreoffice"],
            },
        },
        is_community_member=False,
    )
    edge_row = SimpleNamespace(
        dataset_id=dataset_id, task_id=task_id, task_digest=digest, ordinal=0
    )

    class _Result:
        """Fake SQLAlchemy execution result returning preset rows."""

        def __init__(self, rows: list[Any]) -> None:
            """Store *rows* for `.all()`."""
            self._rows = rows

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._rows

    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[
            _Result([bench_row]),
            _Result([task_row]),
            _Result([edge_row]),
            _Result([]),
            _Result([]),
        ]
    )
    mock_run_times = AsyncMock(
        return_value={
            task_id: RunTimes(
                runs=4,
                median_seconds=95.0,
                p90_seconds=130.0,
                timing="agent",
                lineage="acme/slack-triage-task",
            )
        }
    )
    monkeypatch.setattr(projection, "task_run_times", mock_run_times)

    snapshot = await projection.read_search_v2_snapshot(session)

    assert len(snapshot.benchmarks) == 1
    assert snapshot.benchmarks[0].basename == "office-suite"
    assert len(snapshot.tasks) == 1
    assert snapshot.tasks[0].key == (task_id, digest)
    assert snapshot.tasks[0].is_superseded is True
    assert snapshot.tasks[0].mcps == ("sheets_server",)
    assert snapshot.tasks[0].domains == ("business_operations",)
    assert snapshot.tasks[0].observed_runtime_seconds == 95.0
    assert snapshot.memberships == (
        BenchmarkMembershipEdge(
            dataset_id=dataset_id, task_id=task_id, digest=digest, ordinal=0
        ),
    )
    mock_run_times.assert_awaited_once()
    assert mock_run_times.await_args is not None
    called_ids: set[UUID] = set(mock_run_times.await_args.args[1])
    assert called_ids == {task_id}
    assert mock_run_times.await_args.kwargs["run_keys"] == audience_keys(None)


def test_benchmark_projection_rejects_unknown_date_kind_and_parses_taxonomy() -> None:
    """Unknown release-date kinds raise; malformed taxonomy pairs are ignored."""
    bad_pub = SimpleNamespace(
        dataset_id=uuid4(),
        name="acme/bad-kind",
        org="acme",
        description=None,
        source_published_at=datetime(2026, 6, 1, tzinfo=UTC),
        source_published_at_kind="invented_kind",
        source_published_at_source="https://example.org",
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
    )
    with pytest.raises(ValueError, match="unknown source_published_at_kind"):
        project_benchmark_doc(bad_pub)

    parsed = parse_assigned_taxonomy(
        [
            "domain:finance_accounting",
            "domain:finance_accounting",
            "capability:tool_api_use",
            "unknown_axis:foo",
            "missing_sep",
            "domain:   ",
        ]
    )
    assert parsed == {
        TaxonomyAxis.DOMAIN: ("finance_accounting",),
        TaxonomyAxis.CAPABILITY: ("tool_api_use",),
    }


def test_visibility_scope_distinguishes_listed_accepted_and_public_forks() -> None:
    """Public listed, public fork, and returned-fork rows stay out of SCOPED_PRIVATE."""
    listed_accepted = _task_row(
        visibility=TaskVisibility.LISTED,
        state=ReviewState.ACCEPTED,
        is_community_member=False,
        is_returned_fork=False,
    )
    listed_draft = _task_row(
        visibility=TaskVisibility.LISTED,
        state=ReviewState.DRAFT,
        is_community_member=False,
        is_returned_fork=False,
    )
    public_fork = _task_row(
        visibility=TaskVisibility.PUBLIC_FORK,
        state=ReviewState.DRAFT,
        is_community_member=False,
        is_returned_fork=False,
    )
    returned_fork_row = _task_row(
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.DRAFT,
        is_community_member=False,
        is_returned_fork=True,
    )
    community_row = _task_row(
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.DRAFT,
        is_community_member=True,
        is_returned_fork=False,
    )

    assert projection.classify_task_visibility_scope(listed_accepted) is (
        VisibilityScope.PUBLIC_LISTED
    )
    assert projection.classify_task_visibility_scope(listed_draft) is (
        VisibilityScope.SCOPED_PRIVATE
    )
    assert projection.classify_task_visibility_scope(public_fork) is (
        VisibilityScope.PUBLIC_FORK
    )
    assert projection.classify_task_visibility_scope(returned_fork_row) is (
        VisibilityScope.PUBLIC_FORK
    )
    assert projection.classify_task_visibility_scope(community_row) is (
        VisibilityScope.COMMUNITY_PUBLIC
    )

    viewer = Principal(user_id="user-1", role=Role.CONTRIBUTOR)
    viewer_sql = _compile_pg(task_snapshot_query(principal=viewer))
    assert "task_run_returns" in viewer_sql


def test_project_task_doc_ignores_malformed_jsonb_scalars_and_mappings() -> None:
    """Non-iterable JSONB scalars and mappings never crash or leak dict keys."""
    doc = project_task_doc(
        _task_row(tags=["valid-tag"]),
        metadata_document={
            "judgment": {
                "keywords": 5,
                "software": {"leaked_key": 1},
                "skills": True,
            },
            "declared": {"tags": 123},
            "mcp": {"hints": {"secret_key": "val"}},
        },
    )

    assert doc.keywords == ()
    assert doc.software == ()
    assert doc.skills == ()
    assert doc.mcp_hints == ()
    assert doc.tags == ("valid-tag",)


async def test_load_search_v2_snapshot_uses_repeatable_read_and_pins_dataset_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`load_search_v2_snapshot` opens a fresh REPEATABLE READ READ ONLY transaction."""
    dataset_id = uuid4()
    bench_row = SimpleNamespace(
        dataset_id=dataset_id,
        name="acme/pinned-suite",
        org="acme",
        description=None,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
    )

    class _Result:
        """Fake SQLAlchemy execution result returning preset rows."""

        def __init__(self, rows: list[Any]) -> None:
            """Store *rows* for `.all()`."""
            self._rows = rows

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._rows

    executed: list[object] = []
    began = 0

    class _Tx:
        """Fake async transaction context manager."""

        async def __aenter__(self) -> _Tx:
            """Record transaction entry."""
            nonlocal began
            began += 1
            return self

        async def __aexit__(self, *error: object) -> None:
            """Exit transaction."""

    class _Session:
        """Fake async session recording executed statements."""

        def begin(self) -> _Tx:
            """Return a fresh transaction context."""
            return _Tx()

        async def execute(self, stmt: object) -> _Result:
            """Record each SQL statement and return canned rows."""
            executed.append(stmt)
            if len(executed) == 2:
                return _Result([bench_row])
            return _Result([])

        async def __aenter__(self) -> _Session:
            """Enter session context."""
            return self

        async def __aexit__(self, *error: object) -> None:
            """Exit session context."""

    monkeypatch.setattr(projection, "task_run_times", AsyncMock(return_value={}))

    snapshot = await load_search_v2_snapshot(_Session)  # type: ignore[arg-type]
    assert began == 1
    assert len(snapshot.benchmarks) == 1
    assert "REPEATABLE READ READ ONLY" in str(executed[0])
    membership_sql = _compile_pg(executed[3])
    assert "DISTINCT ON (canonical_dataset_publications.name)" not in membership_sql
    assert str(dataset_id) in membership_sql


async def test_read_search_v2_snapshot_respects_caller_tx_and_run_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`read_search_v2_snapshot` skips SET TRANSACTION and scopes runtime audience."""
    task_row = _task_row(
        document=None,
        assigned=None,
        is_community_member=False,
        is_returned_fork=False,
    )
    executed: list[object] = []

    class _Result:
        """Fake SQLAlchemy execution result returning preset rows."""

        def __init__(self, rows: list[Any]) -> None:
            """Store *rows* for `.all()`."""
            self._rows = rows

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._rows

    async def _fake_execute(stmt: object) -> _Result:
        """Record each SQL statement and return one task row."""
        executed.append(stmt)
        if len(executed) == 2:
            return _Result([task_row])
        return _Result([])

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)
    mock_run_times = AsyncMock(return_value={})
    monkeypatch.setattr(projection, "task_run_times", mock_run_times)

    viewer = Principal(user_id="viewer-1", role=Role.CONTRIBUTOR)
    await projection.read_search_v2_snapshot(session, principal=viewer)
    assert all("SET TRANSACTION" not in str(stmt) for stmt in executed)
    assert mock_run_times.await_args is not None
    assert mock_run_times.await_args.kwargs["run_keys"] == account_run_keys()
    task_metric_queries = [
        _compile_pg(stmt)
        for stmt in executed
        if "task_search_metrics" in _compile_pg(stmt)
    ]
    assert len(task_metric_queries) == 1
    assert "task_search_metrics.audience = 'signed_in'" in task_metric_queries[0]
    assert "'public'" not in task_metric_queries[0]


async def test_task_run_times_honors_explicit_run_keys() -> None:
    """`task_run_times` scopes SQL run keys to *run_keys* when supplied."""
    compiled: list[str] = []

    class _Tuples:
        """Fake SQLAlchemy result returning no rows."""

        def tuples(self) -> list[tuple[Any, ...]]:
            """Return empty tuple rows."""
            return []

    async def _fake_execute(stmt: object) -> _Tuples:
        """Capture compiled PostgreSQL SQL for inspection."""
        compiled.append(_compile_pg(stmt))
        return _Tuples()

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)
    task_id = uuid4()

    await task_run_times(session, [task_id], run_keys=audience_keys(None))
    await task_run_times(session, [task_id])
    assert await task_run_times(session, [task_id], run_keys=()) == {}

    assert "'audience:public'" in compiled[0]
    assert "'audience:signed_in'" not in compiled[0]
    assert "'bench:open'" not in compiled[0]
    assert "'audience:signed_in'" in compiled[1]


def test_project_benchmark_doc_keeps_signed_in_count_none_for_anonymous_row() -> None:
    """Anonymous benchmark rows preserve `signed_in_scored_run_count=None`."""
    row = SimpleNamespace(
        dataset_id=uuid4(),
        name="acme/public-only",
        org="acme",
        description="Public suite.",
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=None,
        public_scored_run_count=7,
    )
    doc = project_benchmark_doc(row)
    assert doc.signed_in_scored_run_count is None
    assert doc.public_scored_run_count == 7


async def test_build_snapshot_loads_only_public_empirical_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared build snapshots query only public metrics and register fields."""
    assert (
        SEARCH_V2_FIELD_REGISTRY.by_name(
            SearchSurface.TASK, "empirical_difficulty_band"
        )
        is not None
    )
    assert (
        SEARCH_V2_FIELD_REGISTRY.by_name(
            SearchSurface.BENCHMARK, "empirical_scored_task_count"
        )
        is not None
    )
    dataset_id = uuid4()
    task_id = uuid4()
    digest = "sha256:" + "c" * 64
    bench_row = SimpleNamespace(
        dataset_id=dataset_id,
        name="acme/bench-a",
        org="acme",
        description="Bench.",
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=3,
        public_scored_run_count=1,
    )
    task_row = _task_row(
        task_id=task_id,
        digest=digest,
        difficulty="hard",
        declared_agent_timeout_sec=900.0,
        document=None,
        assigned=None,
        is_community_member=False,
        is_returned_fork=False,
    )
    edge_row = SimpleNamespace(
        dataset_id=dataset_id, task_id=task_id, task_digest=digest, ordinal=0
    )
    bench_metric_row = SimpleNamespace(
        dataset_id=dataset_id,
        source="public_leaderboard",
        model_count=4,
        strongest_score=0.9,
        weakest_score=0.2,
        mean_score=0.55,
        difficulty_band="medium",
        typical_runtime_sec=48.0,
        scored_task_count=10,
        total_task_count=12,
    )
    task_metric_row = SimpleNamespace(
        task_id=task_id,
        digest=digest,
        source="blended",
        model_count=3,
        strongest_score=0.8,
        weakest_score=0.1,
        mean_score=0.45,
        difficulty_band="medium",
        typical_runtime_sec=32.5,
    )

    class _Result:
        """Fake SQLAlchemy execution result returning preset rows."""

        def __init__(self, rows: list[Any]) -> None:
            """Store *rows* for `.all()`."""
            self._rows = rows

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._rows

    executed: list[str] = []

    async def _fake_execute(stmt: object) -> _Result:
        """Record compiled SQL and return canned rows for each table."""
        sql = _compile_pg(stmt)
        executed.append(sql)
        if "FROM canonical_dataset_publications" in sql:
            return _Result([bench_row])
        if "FROM tasks" in sql:
            return _Result([task_row])
        if "FROM canonical_dataset_tasks" in sql:
            return _Result([edge_row])
        if "FROM benchmark_search_metrics" in sql:
            return _Result([bench_metric_row])
        if "FROM task_search_metrics" in sql:
            return _Result([task_metric_row])
        return _Result([])

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)
    times = AsyncMock(return_value={task_id: RunTimes(runs=2, median_seconds=15.0)})
    monkeypatch.setattr(projection, "task_run_times", times)

    snapshot = await projection.read_search_v2_build_snapshot(session)
    assert snapshot.tasks[0].observed_runtime_seconds is None
    times.assert_not_awaited()
    assert snapshot.benchmarks[0].signed_in_scored_run_count == 3
    assert snapshot.benchmarks[0].public_scored_run_count == 1

    bench_metric_sql = [s for s in executed if "FROM benchmark_search_metrics" in s]
    task_metric_sql = [s for s in executed if "FROM task_search_metrics" in s]
    assert len(bench_metric_sql) == 1
    assert len(task_metric_sql) == 1
    assert "benchmark_search_metrics.audience = 'public'" in bench_metric_sql[0]
    assert "'signed_in'" not in bench_metric_sql[0]
    assert "task_search_metrics.audience = 'public'" in task_metric_sql[0]
    assert "'signed_in'" not in task_metric_sql[0]

    bench = snapshot.benchmarks[0]
    assert bench.empirical_source == "public_leaderboard"
    assert bench.empirical_difficulty_band == "medium"
    assert bench.empirical_scored_task_count == 10
    assert bench.empirical_total_task_count == 12

    task = snapshot.tasks[0]
    assert task.difficulty == "hard"
    assert task.declared_agent_timeout_sec == 900.0
    assert task.empirical_difficulty_band == "medium"
    assert task.empirical_typical_runtime_sec == 32.5
    assert task.empirical_source == "blended"
    assert task.empirical_model_count == 3


def test_empirical_metrics_projection_separates_declared_and_handles_edge_values() -> (
    None
):
    """Empirical fields stay separate from declared fields and preserve 0/0.0/None."""
    task = _task_row(difficulty="easy", declared_agent_timeout_sec=1800.0)
    missing = project_task_doc(task)
    assert missing.difficulty == "easy"
    assert missing.declared_agent_timeout_sec == 1800.0
    assert missing.empirical_source is None
    assert missing.empirical_model_count is None
    assert missing.empirical_mean_score is None
    assert missing.empirical_difficulty_band is None
    assert missing.empirical_typical_runtime_sec is None
    assert missing.projected_facet_values()["empirical_difficulty_band"] == ()

    zero_scores = project_task_doc(
        task,
        empirical_metrics=TaskEmpiricalMetrics(
            source="public_leaderboard",
            model_count=2,
            strongest_score=0.0,
            weakest_score=0.0,
            mean_score=0.0,
            difficulty_band="hard",
            typical_runtime_sec=None,
        ),
    )
    assert zero_scores.difficulty == "easy"
    assert zero_scores.empirical_difficulty_band == "hard"
    assert zero_scores.empirical_strongest_score == 0.0
    assert zero_scores.empirical_weakest_score == 0.0
    assert zero_scores.empirical_mean_score == 0.0
    assert zero_scores.empirical_typical_runtime_sec is None
    assert zero_scores.projected_facet_values()["difficulty"] == ("easy",)
    assert zero_scores.projected_facet_values()["empirical_difficulty_band"] == (
        "hard",
    )

    runtime_only = project_task_doc(
        task,
        run_times=RunTimes(runs=2, median_seconds=15.0, timing="agent"),
        empirical_metrics=TaskEmpiricalMetrics(
            source="internal_ge",
            model_count=0,
            typical_runtime_sec=22.5,
        ),
    )
    assert runtime_only.empirical_model_count == 0
    assert runtime_only.empirical_mean_score is None
    assert runtime_only.empirical_difficulty_band is None
    assert runtime_only.empirical_typical_runtime_sec == 22.5
    assert runtime_only.observed_runtime_seconds == 15.0

    pub = SimpleNamespace(
        dataset_id=uuid4(),
        name="acme/eval-suite",
        org="acme",
        description=None,
        source_published_at=None,
        source_published_at_kind=None,
        source_published_at_source=None,
        signed_in_scored_run_count=0,
        public_scored_run_count=0,
    )
    bench_doc = project_benchmark_doc(
        pub,
        empirical_metrics=BenchmarkEmpiricalMetrics(
            source="internal_ge",
            model_count=0,
            typical_runtime_sec=12.0,
            scored_task_count=0,
            total_task_count=5,
        ),
    )
    assert bench_doc.empirical_model_count == 0
    assert bench_doc.empirical_scored_task_count == 0
    assert bench_doc.empirical_total_task_count == 5
    assert bench_doc.empirical_typical_runtime_sec == 12.0

    with pytest.raises(ValueError, match="unknown empirical metric source"):
        project_task_doc(
            task,
            empirical_metrics=TaskEmpiricalMetrics(
                source="invented",  # type: ignore[arg-type]
                model_count=0,
                typical_runtime_sec=10.0,
            ),
        )
    with pytest.raises(ValueError, match="runtime-only empirical metrics"):
        project_task_doc(
            task,
            empirical_metrics=TaskEmpiricalMetrics(
                source="internal_ge",
                model_count=0,
                typical_runtime_sec=None,
            ),
        )
    with pytest.raises(ValueError, match="ordered weakest <= mean <= strongest"):
        project_task_doc(
            task,
            empirical_metrics=TaskEmpiricalMetrics(
                source="blended",
                model_count=2,
                strongest_score=0.4,
                weakest_score=0.5,
                mean_score=0.45,
            ),
        )
    with pytest.raises(ValueError, match="invalid empirical typical_runtime_sec"):
        project_task_doc(
            task,
            empirical_metrics=TaskEmpiricalMetrics(
                source="internal_ge",
                model_count=0,
                typical_runtime_sec=0.0,
            ),
        )
    with pytest.raises(ValueError, match="invalid empirical task coverage"):
        project_benchmark_doc(
            pub,
            empirical_metrics=BenchmarkEmpiricalMetrics(
                source="public_leaderboard",
                model_count=2,
                strongest_score=0.8,
                weakest_score=0.2,
                mean_score=0.5,
                scored_task_count=6,
                total_task_count=5,
            ),
        )


async def test_load_search_metrics_for_audience_batches_and_pins_digest() -> None:
    """Audience loaders enforce valid audiences, skip empty sets, and pin digests."""
    assert empirical_metric_audience(None) == "public"
    assert (
        empirical_metric_audience(Principal(user_id="u1", role=Role.CONTRIBUTOR))
        == "signed_in"
    )
    assert (
        empirical_metric_audience(Principal(user_id="admin", role=Role.ADMIN))
        == "signed_in"
    )

    session = AsyncMock()
    assert (
        await load_benchmark_search_metrics_for_audience(session, (), audience="public")
        == {}
    )
    assert (
        await load_task_search_metrics_for_audience(session, (), audience="signed_in")
        == {}
    )
    session.execute.assert_not_awaited()

    with pytest.raises(ValueError, match="unknown empirical metric audience"):
        await load_benchmark_search_metrics_for_audience(
            session,
            [uuid4()],
            audience="evidence",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="unknown empirical metric audience"):
        await load_task_search_metrics_for_audience(
            session,
            [(uuid4(), "sha256:" + "a" * 64)],
            audience="all",  # type: ignore[arg-type]
        )

    bench_id = uuid4()
    extra_bench_id = uuid4()
    task_id = uuid4()
    good_digest = "sha256:" + "1" * 64
    stale_digest = "sha256:" + "2" * 64
    compiled: list[str] = []

    class _Rows:
        """Fake SQLAlchemy result returning preset metric rows."""

        def __init__(self, items: list[Any]) -> None:
            """Store *items* for `.all()`."""
            self._items = items

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._items

    async def _fake_execute(stmt: object) -> _Rows:
        """Capture compiled SQL and return matching and non-matching rows."""
        sql = _compile_pg(stmt)
        compiled.append(sql)
        if "FROM benchmark_search_metrics" in sql:
            return _Rows(
                [
                    SimpleNamespace(
                        dataset_id=bench_id,
                        source="public_leaderboard",
                        model_count=3,
                        strongest_score=0.9,
                        weakest_score=0.3,
                        mean_score=0.6,
                        difficulty_band="medium",
                        typical_runtime_sec=40.0,
                        scored_task_count=8,
                        total_task_count=10,
                    ),
                    SimpleNamespace(
                        dataset_id=extra_bench_id,
                        source="internal_ge",
                        model_count=0,
                        strongest_score=None,
                        weakest_score=None,
                        mean_score=None,
                        difficulty_band=None,
                        typical_runtime_sec=10.0,
                        scored_task_count=0,
                        total_task_count=1,
                    ),
                ]
            )
        return _Rows(
            [
                SimpleNamespace(
                    task_id=task_id,
                    digest=stale_digest,
                    source="internal_ge",
                    model_count=2,
                    strongest_score=0.9,
                    weakest_score=0.8,
                    mean_score=0.85,
                    difficulty_band="easy",
                    typical_runtime_sec=12.0,
                ),
                SimpleNamespace(
                    task_id=task_id,
                    digest=good_digest,
                    source="blended",
                    model_count=2,
                    strongest_score=0.7,
                    weakest_score=0.1,
                    mean_score=0.4,
                    difficulty_band="medium",
                    typical_runtime_sec=25.0,
                ),
            ]
        )

    session.execute = AsyncMock(side_effect=_fake_execute)
    bench_metrics = await load_benchmark_search_metrics_for_audience(
        session, [bench_id], audience="signed_in"
    )
    assert set(bench_metrics) == {bench_id}
    assert bench_metrics[bench_id].difficulty_band == "medium"
    assert "benchmark_search_metrics.audience = 'signed_in'" in compiled[0]

    task_metrics = await load_task_search_metrics_for_audience(
        session, [(task_id, good_digest)], audience="public"
    )
    assert set(task_metrics) == {(task_id, good_digest)}
    assert task_metrics[(task_id, good_digest)].source == "blended"
    assert "task_search_metrics.audience = 'public'" in compiled[1]

    with pytest.raises(ValueError, match="anonymous snapshots may read only public"):
        await projection._read_snapshot(
            session,
            current_benchmark_snapshot_query(principal=None),
            task_snapshot_query(principal=None),
            principal=None,
            metric_audience="signed_in",
            include_run_times=False,
        )


def test_search_field_registry_enforces_empirical_provenance_separations() -> None:
    """Registry rejects colliding provenance on declared vs empirical fields."""
    bad_diff = SearchFieldRegistry(
        fields=(
            SearchFieldSpec(
                name="difficulty",
                surface=SearchSurface.TASK,
                role=FieldRole.FACET,
                provenance=FieldProvenance.SUPPLIED,
                source="tasks.difficulty",
            ),
            SearchFieldSpec(
                name="empirical_difficulty_band",
                surface=SearchSurface.TASK,
                role=FieldRole.FACET,
                provenance=FieldProvenance.SUPPLIED,
                source="task_search_metrics.difficulty_band",
            ),
        )
    )
    with pytest.raises(ValueError, match="declared difficulty and empirical"):
        bad_diff.validate()

    bad_runtime = SearchFieldRegistry(
        fields=(
            SearchFieldSpec(
                name="declared_agent_timeout_sec",
                surface=SearchSurface.TASK,
                role=FieldRole.NUMERIC,
                provenance=FieldProvenance.SUPPLIED,
                source="tasks.declared_agent_timeout_sec",
            ),
            SearchFieldSpec(
                name="empirical_typical_runtime_sec",
                surface=SearchSurface.TASK,
                role=FieldRole.NUMERIC,
                provenance=FieldProvenance.SUPPLIED,
                source="task_search_metrics.typical_runtime_sec",
            ),
        )
    )
    with pytest.raises(ValueError, match="empirical typical runtime and declared"):
        bad_runtime.validate()


async def test_metric_loaders_chunk_large_uuid_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Metric loaders split large ID sets into bounded `uuid_array` queries."""
    monkeypatch.setattr(projection, "_METRIC_LOOKUP_CHUNK_SIZE", 2)
    bench_ids = sorted(uuid4() for _ in range(5))
    task_ids = sorted(uuid4() for _ in range(5))
    digests = [f"sha256:{i:064x}" for i in range(5)]
    bench_chunks: list[list[UUID]] = []
    task_chunks: list[list[UUID]] = []

    class _Rows:
        """Fake SQLAlchemy result returning preset rows."""

        def __init__(self, items: list[Any]) -> None:
            """Store *items* for `.all()`."""
            self._items = items

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._items

    async def _fake_execute(stmt: Any) -> _Rows:
        compiled = stmt.compile(dialect=postgresql.dialect())
        params = compiled.params
        ids = next(val for val in params.values() if isinstance(val, list))
        sql = str(compiled)
        if "FROM benchmark_search_metrics" in sql:
            bench_chunks.append(list(ids))
            return _Rows(
                [
                    SimpleNamespace(
                        dataset_id=did,
                        source="public_leaderboard",
                        model_count=2,
                        strongest_score=0.9,
                        weakest_score=0.3,
                        mean_score=0.6,
                        difficulty_band="medium",
                        typical_runtime_sec=20.0,
                        scored_task_count=1,
                        total_task_count=1,
                    )
                    for did in ids
                ]
            )
        task_chunks.append(list(ids))
        digest_by_id = dict(zip(task_ids, digests, strict=True))
        return _Rows(
            [
                SimpleNamespace(
                    task_id=tid,
                    digest=digest_by_id[tid],
                    source="blended",
                    model_count=3,
                    strongest_score=0.8,
                    weakest_score=0.2,
                    mean_score=0.5,
                    difficulty_band="medium",
                    typical_runtime_sec=15.0,
                )
                for tid in ids
            ]
        )

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)

    bench_found = await load_benchmark_search_metrics_for_audience(
        session, bench_ids, audience="public"
    )
    assert [len(chunk) for chunk in bench_chunks] == [2, 2, 1]
    assert set(bench_found) == set(bench_ids)

    task_keys = list(zip(task_ids, digests, strict=True))
    task_found = await load_task_search_metrics_for_audience(
        session, task_keys, audience="public"
    )
    assert [len(chunk) for chunk in task_chunks] == [2, 2, 1]
    assert set(task_found) == set(task_keys)


@pytest.mark.timeout(5, func_only=True)
async def test_read_search_v2_snapshot_projects_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_read_snapshot` runs row projection off the asyncio event loop."""
    task_row = _task_row(
        document={"judgment": {"summary": "Generated"}},
        assigned=["domain:software_engineering"],
        is_community_member=False,
        is_returned_fork=False,
    )

    class _Rows:
        """Fake SQLAlchemy result returning preset rows."""

        def __init__(self, items: list[Any]) -> None:
            """Store *items* for `.all()`."""
            self._items = items

        def all(self) -> list[Any]:
            """Return stored rows."""
            return self._items

    executed = 0

    async def _fake_execute(_stmt: object) -> _Rows:
        nonlocal executed
        executed += 1
        if executed == 2:
            return _Rows([task_row])
        return _Rows([])

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=_fake_execute)

    loop_thread = threading.get_ident()
    seen_threads: set[int] = set()
    active = threading.Event()
    ticked = threading.Event()
    ticks = 0
    stop = asyncio.Event()
    real_project = projection.project_task_doc

    def _guarded(*args: object, **kwargs: object) -> Any:
        seen_threads.add(threading.get_ident())
        active.set()
        try:
            ticked.wait(timeout=0.2)
            return real_project(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            active.clear()

    monkeypatch.setattr(projection, "project_task_doc", _guarded)

    async def _canary() -> None:
        nonlocal ticks
        while not stop.is_set():
            if active.is_set():
                ticks += 1
                if ticks >= 3:
                    ticked.set()
            await asyncio.sleep(0.001)

    canary_task = asyncio.create_task(_canary())
    try:
        snap = await projection.read_search_v2_build_snapshot(session)
    finally:
        stop.set()
        await canary_task

    assert len(snap.tasks) == 1
    assert ticked.is_set()
    assert ticks >= 3
    assert seen_threads and loop_thread not in seen_threads
