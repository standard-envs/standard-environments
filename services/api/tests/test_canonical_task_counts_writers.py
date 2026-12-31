"""Write-path audit and integration unit tests for canonical benchmark task counts."""

from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import ScoreRefreshQueue
from ge_api.routers import custom_benchmarks as custom_benchmarks_router
from ge_api.services import (
    benchmark_deletion,
    benchmark_publishing,
    benchmark_sharing,
    canonical_task_counts,
    cli_run_import,
    custom_benchmarks,
    owner_trust,
    review,
    score_projection,
    user_roles,
    visibility,
)
from ge_api.services.cli_run_artifacts import DatasetRunInventory
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _scalars_result(items: list[object]) -> MagicMock:
    """Return a mock Result whose .all()/.scalars() yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.scalars.return_value = items
    return result


@pytest.mark.asyncio
async def test_score_projection_project_and_mark_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_project_and_mark` recounts the projected family alone, also when its job ends
    the run; the run's other families still get their boards marked."""
    refresh, published = AsyncMock(return_value=1), AsyncMock(return_value=0)
    marked = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "refresh_canonical_task_counts", refresh)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts", published
    )
    monkeypatch.setattr(score_projection, "project_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_note_projection", Mock())
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr("ge_api.services.analyze_rebuild.request_rebuilds", Mock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr("ge_api.services.analyze_stats.mark_family_boards", marked)
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )

    session = MagicMock()
    session.sync_session = MagicMock()
    run = {("org", "main"), ("org", "ended")}
    plan = SimpleNamespace(
        rows=[SimpleNamespace(queue_id=1, job_id=uuid4())],
        jobs=set(),
        ended=run,
        finished=set(),
        holds=True,
        closed={uuid4()},
        going=False,
        marks_family=False,
        marks=run,
        removes=False,
    )
    tally = SimpleNamespace(
        laps={},
        line=SimpleNamespace(events=[], ended=0),
        projected=set(),
    )

    await score_projection._project_and_mark(session, "org", "main", plan, tally)  # type: ignore[arg-type]

    refresh.assert_awaited_once_with(session, families={("org", "main")})
    published.assert_awaited_once_with(session, families={("org", "main")})
    marked.assert_awaited_once_with(session, run, jobs=set(), settled=None)


@pytest.mark.asyncio
async def test_score_projection_skip_unscored_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`skip_unscored` refreshes canonical task counts for skipped families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "refresh_canonical_task_counts", refresh)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        canonical_task_counts, "lock_canonical_members", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        score_projection, "_unlocked_unscored", AsyncMock(return_value={("org", "t1")})
    )
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_family_boards", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.campaign_cells.follow_queued_jobs", AsyncMock()
    )

    session = MagicMock()
    session.begin_nested.return_value.__aenter__ = AsyncMock(return_value=None)
    session.begin_nested.return_value.__aexit__ = AsyncMock(return_value=False)
    queued = [SimpleNamespace(queue_id=1, task_org="org", task_name="t1")]

    remaining = await score_projection.skip_unscored(session, queued)

    assert remaining == []
    refresh.assert_awaited_once_with(session, families={("org", "t1")})


@pytest.mark.asyncio
async def test_score_projection_mark_skipped_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_mark_skipped` refreshes canonical counts for deferred unscored families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "refresh_canonical_task_counts", refresh)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_family_boards", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )

    async def fake_isolated(_session, fn):
        """Invoke *fn* directly without starting an isolated session."""
        await fn()
        return None

    monkeypatch.setattr(score_projection, "_isolated", fake_isolated)
    session = MagicMock()

    await score_projection._mark_skipped(session, {("org", "t2"): [7]})

    refresh.assert_awaited_once_with(session, families={("org", "t2")})


@pytest.mark.asyncio
async def test_startup_reconciliation_runs_refresh_all_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker startup reconciliation reconciles canonical counts with publications."""
    called = AsyncMock(return_value=0)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_all_canonical_task_counts", called
    )
    monkeypatch.setattr(
        score_projection, "backfill_stored_inputs", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_stale_sentinels", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_unstarted_receipts", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_refusal_labels", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_failure_classes", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_lineage_retained", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection, "queue_missing_ttft", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        score_projection,
        "queue_published_nonpublic_benchmarks",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        score_projection, "_project_families", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_every_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_all_publication_run_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.reconcile_publication_current_flags",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.backfill_dataset_headers", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.backfill_stored_pages", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_roundless_pages", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_untimed_pages", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_pages_missing_row_fields",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.backfill_board_sections",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_model_refresh.backfill_model_setups",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.backfill_task_totals",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.ask_regrade_coverage_rebuilds",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(
        "ge_api.services.benchmark_reader_totals.backfill_reader_totals",
        AsyncMock(return_value=0),
    )

    @asynccontextmanager
    async def sessions():
        """Yield a stub async session with a no-op AsyncMock commit."""
        yield SimpleNamespace(commit=AsyncMock())

    await score_projection.project_queued(sessions)  # type: ignore[arg-type]

    called.assert_awaited_once_with(sessions)


@pytest.mark.asyncio
async def test_cli_run_import_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`apply_cli_run_import` refreshes canonical task counts in its mark hook."""
    pub_refresh = AsyncMock(return_value=1)
    task_refresh = AsyncMock(return_value=1)
    member_lock = AsyncMock(return_value=[("o", "t")])
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        pub_refresh,
    )
    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", member_lock)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", task_refresh
    )

    async def fake_project_then_mark(_session, mark):
        """Run *mark* immediately inside the import stub."""
        await mark()

    monkeypatch.setattr(score_projection, "project_then_mark", fake_project_then_mark)
    dataset_id = uuid4()
    item = SimpleNamespace(
        run_exists=True,
        analysis_exists=True,
        run_job_id=uuid4(),
        analysis_job_id=uuid4(),
        target=SimpleNamespace(task=SimpleNamespace(org="o", name="t")),
        artifact=SimpleNamespace(
            source_trial_id=uuid4(),
            trial_name="t-1",
            source_job_dir="/tmp/job",
            source_trial_dir="/tmp/trial",
            trial_digest="sha256:" + "a" * 64,
            job_digest="sha256:" + "b" * 64,
            analysis=SimpleNamespace(
                source_analysis_trial_id=uuid4(),
                source_job_dir="/tmp/ajob",
                source_trial_dir="/tmp/atrial",
                trial_digest="sha256:" + "c" * 64,
                job_digest="sha256:" + "d" * 64,
                report={},
                source_report_path="/tmp/report",
                report_digest="sha256:" + "e" * 64,
            ),
        ),
    )
    monkeypatch.setattr(
        cli_run_import, "_resolve_evidence_policy", lambda _inv, pol: pol
    )
    monkeypatch.setattr(
        cli_run_import, "_plan", AsyncMock(return_value=([item], 1, dataset_id, ()))
    )
    monkeypatch.setattr(cli_run_import, "prelock_trial_identities", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_ingest_run", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_ingest_analysis", AsyncMock())
    monkeypatch.setattr(cli_run_import, "_recorded_snapshots", AsyncMock())
    monkeypatch.setattr(
        cli_run_import,
        "_store_planned_evidence",
        AsyncMock(return_value={item.run_job_id: None, item.analysis_job_id: None}),
    )
    monkeypatch.setattr(
        cli_run_import, "_attach_artifacts", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(cli_run_import, "_candidate_payload", lambda _: {})
    monkeypatch.setattr(
        cli_run_import, "_safe_job_config", lambda _: {"agents": [{"name": "a"}]}
    )
    monkeypatch.setattr(
        cli_run_import, "_validate_typed_call_source", lambda *a, **k: None
    )
    monkeypatch.setattr(cli_run_import, "_batch_pre_upload_validation", lambda _: None)
    monkeypatch.setattr(cli_run_import, "_observed_count", AsyncMock(return_value=1))
    monkeypatch.setattr(
        cli_run_import, "_report", lambda *a, **k: SimpleNamespace(ok=True)
    )

    @asynccontextmanager
    async def nested():
        """Enter a no-op savepoint context manager."""
        yield

    session = SimpleNamespace(begin_nested=nested)
    await cli_run_import.apply_cli_run_import(
        lambda: nullcontext(session),  # type: ignore[arg-type]
        DatasetRunInventory("example/benchmark", "accepted-run", ()),
        Principal(user_id="u1", role=Role.ADMIN),
        storage=Mock(),
        private_storage=Mock(),
        snapshot_root=Path("/tmp"),
    )

    member_lock.assert_awaited_once_with(
        session, families=[("o", "t")], dataset_ids=[dataset_id]
    )
    task_refresh.assert_awaited_once_with(
        session, families=[("o", "t")], dataset_ids=[dataset_id]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prior", "forks"),
    [(set(), set()), ({("mercor", "old")}, {("fork", "f")})],
)
async def test_harbor_dataset_publish_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
    prior: set[tuple[str, str]],
    forks: set[tuple[str, str]],
) -> None:
    """Publishing prelocks its new, prior-current and fork families, locks canonical
    members before families, and refreshes counts."""
    from ge_api.db.tables import Dataset
    from ge_api.services import harbor_dataset_publish, lock_order, publication_ranking

    dataset_id = uuid4()
    events: list[str] = []
    task_obj = SimpleNamespace(org="mercor", name="task-1", task_id=uuid4())

    class _FakePublishSession:
        """Minimal session stub recording added models and SQL stages."""

        def __init__(self) -> None:
            """Initialize the recorded model list."""
            self.added: list[object] = []

        def add(self, obj: object) -> None:
            """Record *obj* and assign a synthetic Dataset primary key."""
            self.added.append(obj)
            if isinstance(obj, Dataset):
                obj.dataset_id = dataset_id

        async def flush(self) -> None:
            """Record a flush stage event."""
            events.append("flush")

        async def execute(self, _stmt: object) -> None:
            """Record a statement execution event."""
            events.append("execute")

    session = _FakePublishSession()
    ingest = AsyncMock(return_value=[SimpleNamespace(task=task_obj)])
    monkeypatch.setattr(harbor_dataset_publish, "index_prepared_bundles", ingest)
    monkeypatch.setattr(
        harbor_dataset_publish, "_legacy_content_hash", lambda _v: "hash123"
    )
    monkeypatch.setattr(harbor_dataset_publish, "_write_private_apps", AsyncMock())
    monkeypatch.setattr(harbor_dataset_publish, "mark_dataset_round_registry", Mock())
    monkeypatch.setattr(harbor_dataset_publish, "project_then_mark", AsyncMock())
    monkeypatch.setattr(harbor_dataset_publish, "refresh_listings", AsyncMock())
    monkeypatch.setattr(
        harbor_dataset_publish, "_mark_publication_current", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.canonical_task_counts.publication_trial_families",
        AsyncMock(return_value=({("fork", "child")}, {("other", "co-run")})),
    )
    monkeypatch.setattr(
        publication_ranking,
        "publication_families_for_name",
        AsyncMock(return_value=prior),
        raising=False,
    )
    fork_lookup = AsyncMock(return_value=forks)
    monkeypatch.setattr(publication_ranking, "returned_fork_families", fork_lookup)
    monkeypatch.setattr(
        publication_ranking,
        "refresh_publication_run_counts",
        AsyncMock(side_effect=lambda *_a, **_k: events.append("pub_refresh")),
    )
    lock_members = AsyncMock(
        side_effect=lambda *_a, **_k: events.append("lock_members")
    )
    lock_fam = AsyncMock(side_effect=lambda *_a, **_k: events.append("lock_families"))
    task_refresh = AsyncMock(
        side_effect=lambda *_a, **_k: events.append("task_refresh")
    )
    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", lock_members)
    monkeypatch.setattr(lock_order, "lock_families", lock_fam)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", task_refresh
    )

    ds_model = SimpleNamespace(
        name="mercor/apex",
        version="1.0",
        description="Suite",
        source_revision=SimpleNamespace(kind="release", value="v1.0"),
        model_dump=lambda mode="json": {"name": "mercor/apex"},
    )
    validated = SimpleNamespace(
        manifest=SimpleNamespace(
            dataset=ds_model,
            format_version="ge.harbor-dataset-manifest/v1",
            converter=SimpleNamespace(
                name="harbor",
                version="0.1",
                source_commit=None,
                mapping_digest="sha256:" + "0" * 64,
            ),
            harbor=SimpleNamespace(version="0.2", source_commit=None),
            provenance=SimpleNamespace(
                upstream=None,
                source_digest=None,
                source_published_at=datetime(2026, 6, 1, tzinfo=UTC),
                source_published_at_source=None,
                source_published_at_kind=None,
                license_expression="Apache-2.0",
                license_source=None,
                notices=[],
            ),
        ),
        manifest_digest="sha256:" + "1" * 64,
        components=[],
        tasks=[
            SimpleNamespace(
                record=SimpleNamespace(
                    ordinal=0,
                    source_task_id=None,
                    harbor_name="task-1",
                    bundle_path="tasks/task-1",
                    bundle_digest="sha256:" + "2" * 64,
                    bundle_manifest_digest="sha256:" + "3" * 64,
                    topology=SimpleNamespace(
                        step_count=1,
                        verifier_environment_mode="shared",
                        environment_type="docker",
                        criterion_count=1,
                        dimensions=[],
                    ),
                    app_identities=[],
                )
            )
        ],
    )
    publisher = object.__new__(harbor_dataset_publish.PostgresDatasetPublisher)
    publisher._principal = SimpleNamespace(user_id="admin-1")  # type: ignore[assignment]
    publisher._taxonomy_report = None
    publisher._taxonomy_report_digest = None

    out_id = await publisher._publish_locked(
        session,  # type: ignore[arg-type]
        validated,  # type: ignore[arg-type]
        harbor_dataset_publish.UploadedDataset(
            tasks=(Mock(metadata=task_obj, digest="sha256:" + "2" * 64),),
            components=(),
            objects=(),
        ),
        SimpleNamespace(components=[], private_apps=[]),  # type: ignore[arg-type]
    )
    assert out_id == dataset_id
    # The ingest locks every member row the publish locks later, before its writes.
    (indexed,) = ingest.await_args_list
    families = {("mercor", "task-1"), ("fork", "child")} | prior
    assert fork_lookup.await_args is not None
    assert fork_lookup.await_args.args[1] == families
    assert indexed.kwargs["member_families"] == families | forks | {("other", "co-run")}
    lock_members.assert_awaited_once_with(
        session, families=families | forks, dataset_ids=[dataset_id]
    )
    task_refresh.assert_awaited_once_with(session, dataset_ids=[dataset_id])
    assert events.index("lock_members") < events.index("lock_families")
    assert events.index("pub_refresh") < events.index("task_refresh")


@pytest.mark.asyncio
async def test_review_transition_queues_family_and_refreshes_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review state change queues refresh on ACCEPTED edge and updates readiness."""
    events: list[str] = []

    async def _exec(stmt):
        """Record SQL *stmt* text and return an empty scalar result."""
        events.append(str(stmt))
        return _scalars_result([])

    async def _lock_members(*_a, **_k):
        """Record canonical member lock ordering and return one family."""
        events.append("lock_members")
        return [("o", "n")]

    readiness = AsyncMock(return_value=1)
    member_lock = AsyncMock(side_effect=_lock_members)
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", member_lock)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", readiness
    )
    task_id = uuid4()
    sub = SimpleNamespace(
        submission_id=uuid4(),
        task_id=task_id,
        state=ReviewState.IN_REVIEW,
        decided_at=None,
    )
    session = AsyncMock()
    session.execute.side_effect = _exec
    await review.transition(
        session,
        sub,  # type: ignore[arg-type]
        target=ReviewState.ACCEPTED,
    )
    member_lock.assert_awaited_once_with(session, tasks=[task_id])
    readiness.assert_awaited_once_with(session, [task_id])
    assert "FOR UPDATE" in events[0]
    assert events.index("lock_members") > 0
    inserted = any("score_refresh_queue" in ev for ev in events)
    assert inserted


@pytest.mark.asyncio
async def test_visibility_change_queues_score_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing task visibility queues `(org, name)` into `ScoreRefreshQueue`."""
    monkeypatch.setattr(
        visibility, "_locked_task", AsyncMock(side_effect=lambda _s, t: t)
    )
    monkeypatch.setattr(visibility, "_require_security_approval", AsyncMock())
    member_lock = AsyncMock(return_value=[("o", "n")])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", member_lock)
    session = AsyncMock()
    session.add = Mock()
    task = SimpleNamespace(
        task_id=uuid4(),
        org="o",
        name="n",
        contributor_id="u1",
        visibility=TaskVisibility.PRIVATE,
        state=ReviewState.ACCEPTED,
    )
    await visibility.set_visibility(
        session,
        task,  # type: ignore[arg-type]
        Principal(user_id="u1", role=Role.CONTRIBUTOR),
        TaskVisibility.SHARED,
    )
    member_lock.assert_awaited_once_with(session, tasks=[task.task_id])
    queued = [
        c.args[0]
        for c in session.add.call_args_list
        if isinstance(c.args[0], ScoreRefreshQueue)
    ]
    assert len(queued) == 1 and (queued[0].task_org, queued[0].task_name) == ("o", "n")


@pytest.mark.asyncio
async def test_owner_trust_refreshes_canonical_member_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recording owner trust refreshes canonical member `run_readiness`."""
    readiness = AsyncMock(return_value=1)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", readiness
    )
    task_id = uuid4()
    session = AsyncMock()
    session.scalar.return_value = None
    session.get.side_effect = [
        SimpleNamespace(schema_valid=True),
        SimpleNamespace(task_id=task_id),
    ]
    monkeypatch.setattr(owner_trust, "TRUSTABLE_VISIBILITY", {TaskVisibility.BENCHMARK})

    @asynccontextmanager
    async def fake_view(*_a, **_k):
        """Yield a temporary path placeholder for `admission_view`."""
        yield Path("/tmp")

    monkeypatch.setattr(owner_trust, "admission_view", fake_view)
    monkeypatch.setattr(
        owner_trust, "inspect_image_sources", Mock(return_value=["python:3.12"])
    )
    monkeypatch.setattr(owner_trust, "approved_source_images", Mock())
    storage = Mock()
    storage.is_transient.return_value = False
    task = SimpleNamespace(
        task_id=task_id,
        digest="sha256:" + "0" * 64,
        contributor_id="u1",
        visibility=TaskVisibility.BENCHMARK,
        state=ReviewState.SUBMITTED,
        archive_digest="sha256:" + "1" * 64,
        runtime_image_policy=None,
    )
    await owner_trust.trust_task(
        session,
        storage=storage,
        task=task,  # type: ignore[arg-type]
        principal=Principal(user_id="u1", role=Role.CONTRIBUTOR),
        evidence={"nop_reward": 0.0, "oracle_reward": 1.0},
    )
    readiness.assert_awaited_once_with(session, [task_id])


@pytest.mark.asyncio
async def test_task_share_grant_and_revoke_queue_score_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TaskShare grant and revoke both lock the task's member rows and keys, then queue
    `(task.org, task.name)`."""
    monkeypatch.setattr(
        visibility, "_locked_task", AsyncMock(side_effect=lambda _s, t: t)
    )
    monkeypatch.setattr(visibility, "_require_security_approval", AsyncMock())
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock_writes)
    session = AsyncMock()
    session.get.return_value = None
    session.add = Mock()
    task = SimpleNamespace(task_id=uuid4(), org="o", name="t", contributor_id="owner")
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)

    await visibility.grant_share(session, task, owner, "guest")  # type: ignore[arg-type]
    lock_writes.assert_awaited_once_with(
        session, keys=[task.task_id], families=[("o", "t")]
    )
    queued_grant = [
        c.args[0]
        for c in session.add.call_args_list
        if isinstance(c.args[0], ScoreRefreshQueue)
    ]
    assert len(queued_grant) == 1

    session.add.reset_mock()
    session.execute.reset_mock()
    lock_writes.reset_mock()
    session.execute.return_value = SimpleNamespace(rowcount=1)
    lock_members = AsyncMock(return_value=[("o", "t")])
    monkeypatch.setattr(canonical_task_counts, "lock_canonical_members", lock_members)
    assert await visibility.revoke_share(session, task, owner, "guest") is True  # type: ignore[arg-type]
    lock_writes.assert_awaited_once_with(
        session, keys=[task.task_id], families=[("o", "t")]
    )
    lock_members.assert_awaited_once_with(session, families=[("o", "t")])
    assert any(
        "canonical_task_viewer_counts" in str(c.args[0])
        for c in session.execute.await_args_list
    )
    queued_revoke = [
        c.args[0]
        for c in session.add.call_args_list
        if isinstance(c.args[0], ScoreRefreshQueue)
    ]
    assert len(queued_revoke) == 1


@pytest.mark.asyncio
async def test_benchmark_share_grant_and_revoke_queue_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CustomBenchmarkShare grant and revoke queue touched benchmark families."""
    queue = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    bid = uuid4()
    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(user_id="guest")]
    monkeypatch.setattr(
        benchmark_sharing,
        "require_grant_change",
        AsyncMock(return_value=SimpleNamespace(benchmark_id=bid, owner_id="owner")),
    )
    monkeypatch.setattr(benchmark_sharing, "require_approved_members", AsyncMock())

    # New grant (can_edit=True) queues; repeated grant (already existed) skips queue.
    session.scalar.return_value = "guest"
    await benchmark_sharing.grant_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        bid,
        "guest@example.com",
        can_edit=True,
    )
    queue.assert_awaited_once_with(session, bid)

    queue.reset_mock()
    session.scalar.return_value = None
    await benchmark_sharing.grant_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        bid,
        "guest@example.com",
        can_edit=True,
    )
    queue.assert_not_awaited()

    # Non-edit repeat grant skips queue; new non-edit grant queues.
    queue.reset_mock()
    session.execute.return_value = SimpleNamespace(one=lambda: (False, "guest"))
    await benchmark_sharing.grant_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        bid,
        "guest@example.com",
        can_edit=False,
    )
    queue.assert_not_awaited()

    session.execute.return_value = SimpleNamespace(one=lambda: (True, None))
    await benchmark_sharing.grant_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        bid,
        "guest@example.com",
        can_edit=False,
    )
    queue.assert_awaited_once_with(session, bid)

    fams = [("org", "task")]
    resolve = AsyncMock(return_value=fams)
    invalidate = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "benchmark_families", resolve)
    monkeypatch.setattr(
        canonical_task_counts, "invalidate_viewer_overrides", invalidate
    )
    queue.reset_mock()
    monkeypatch.setattr(custom_benchmarks_router, "require_grant_change", AsyncMock())
    monkeypatch.setattr(custom_benchmarks_router, "lock_board_keys", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.live_changes.notify_comparison_definition", AsyncMock()
    )
    session.scalar.return_value = "guest"
    await custom_benchmarks_router.remove_benchmark_share(
        bid, "guest", Principal(user_id="owner", role=Role.CONTRIBUTOR), session
    )
    resolve.assert_awaited_once_with(session, bid)
    invalidate.assert_awaited_with(session, "guest", families=fams)
    queue.assert_awaited_with(session, bid, families=fams)


@pytest.mark.asyncio
async def test_benchmark_publish_archive_delete_queue_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish/unpublish, archive, and delete lock the benchmark's member rows, then
    queue touched benchmark families."""
    queue = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    lock_writes = AsyncMock(return_value=[])
    monkeypatch.setattr(canonical_task_counts, "lock_benchmark_writes", lock_writes)
    bid = uuid4()
    admin = Principal(user_id="adm", role=Role.ADMIN)
    bm = SimpleNamespace(
        benchmark_id=bid,
        owner_id="adm",
        organization_id=None,
        visibility="private",
        published_at=None,
        published_by=None,
        archived_at=None,
        deletion_started_at=None,
    )
    session = AsyncMock()
    session.info = {}
    monkeypatch.setattr(benchmark_publishing, "load_owned", AsyncMock(return_value=bm))
    monkeypatch.setattr(benchmark_publishing, "require_live", Mock())
    monkeypatch.setattr(benchmark_publishing, "require_approved_members", AsyncMock())
    monkeypatch.setattr(benchmark_publishing, "publication_changed", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.campaign_comparison.mark_campaign_comparisons", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.score_projection.project_then_mark", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_publication_scope_boards", AsyncMock()
    )
    await benchmark_publishing.set_published(session, admin, bid, published=True)
    lock_writes.assert_awaited_once_with(session, bid)
    queue.assert_awaited_with(session, bid)

    queue.reset_mock()
    monkeypatch.setattr(custom_benchmarks, "load_owned", AsyncMock(return_value=bm))
    monkeypatch.setattr(custom_benchmarks, "require_live", Mock())
    monkeypatch.setattr(custom_benchmarks, "require_unpublished", Mock())
    monkeypatch.setattr(custom_benchmarks, "close_listing", AsyncMock())
    monkeypatch.setattr(custom_benchmarks, "is_published", lambda _: False)
    bm.published_at = None
    lock_writes.reset_mock()
    await custom_benchmarks.archive_custom_benchmark(session, admin, bid)
    lock_writes.assert_awaited_once_with(session, bid)
    queue.assert_awaited_with(session, bid)

    queue.reset_mock()
    monkeypatch.setattr(
        benchmark_deletion, "preview_job_ids", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        benchmark_deletion, "lock_job_identities", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        benchmark_deletion, "_deletable", AsyncMock(return_value=(bm, None))
    )
    monkeypatch.setattr(
        benchmark_deletion, "_submitters", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        benchmark_deletion,
        "_job_ids",
        Mock(return_value=sa.select(sa.literal(uuid4()))),
    )
    monkeypatch.setattr(benchmark_deletion, "drop_benchmark_board_keys", AsyncMock())
    monkeypatch.setattr(benchmark_deletion, "is_published", lambda _: False)
    monkeypatch.setattr(
        benchmark_deletion,
        "delete_owned_runs",
        AsyncMock(return_value={"deleted_job_ids": [], "failed_job_ids": []}),
    )
    monkeypatch.setattr(benchmark_deletion, "store_benchmark_board_keys", AsyncMock())
    monkeypatch.setattr(benchmark_deletion, "lock_owners", AsyncMock())
    monkeypatch.setattr(
        "ge_api.services.campaigns.end_benchmark_campaigns", AsyncMock()
    )
    monkeypatch.setattr(benchmark_deletion, "publication_changed", AsyncMock())
    monkeypatch.setattr(benchmark_deletion, "close_listing", AsyncMock())
    monkeypatch.setattr(benchmark_deletion, "_open_jobs", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        benchmark_deletion, "_drop_totals", Mock(return_value=sa.text("SELECT 1"))
    )
    session.scalars.return_value = []
    session.execute.return_value = MagicMock(__iter__=lambda self: iter([]))
    lock_writes.reset_mock()
    await benchmark_deletion.delete_benchmark(
        session,
        admin,
        bid,
        "preview-tok",
        live_relay_store=Mock(),
        data_root=Path("/tmp"),
    )
    # Once per transaction: the deletion fence, then the archive or delete.
    assert lock_writes.await_args_list == [call(session, bid), call(session, bid)]
    queue.assert_awaited_with(session, bid)


@pytest.mark.asyncio
async def test_role_change_crossing_admin_boundary_refreshes_user_viewer_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Promoting/demoting across ADMIN_ROLES recomputes user:<id> overrides."""
    refresh_user = AsyncMock(return_value=1)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_user_canonical_task_counts", refresh_user
    )
    monkeypatch.setattr(user_roles, "lock_user_identities", AsyncMock())
    monkeypatch.setattr(user_roles, "lock_board_keys", AsyncMock())
    monkeypatch.setattr(user_roles, "mark_access_looks", AsyncMock())
    monkeypatch.setattr(user_roles, "provision_contributor", AsyncMock())
    monkeypatch.setattr(user_roles, "store_account_board_keys", AsyncMock())
    monkeypatch.setattr(
        user_roles.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=SimpleNamespace(user_id="u1")),
    )
    user = SimpleNamespace(user_id="u1", role=Role.CONTRIBUTOR, is_active=True)
    session = AsyncMock()
    session.get.return_value = user

    await user_roles.set_role(session, "u1", Role.DEV)
    refresh_user.assert_awaited_once_with(session, "u1")


@pytest.mark.asyncio
async def test_role_change_refreshes_shared_only_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Role demotion refreshes families reachable only via task or benchmark shares."""
    captured: dict[str, object] = {}

    async def fake_refresh(_session, **kwargs):
        """Capture families refreshed for the role-changed user."""
        captured.update(kwargs)
        return len(kwargs.get("families", ()))

    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", fake_refresh
    )
    session = AsyncMock(
        execute=AsyncMock(
            return_value=_scalars_result([("shared-org", "bench-shared")])
        )
    )
    changed = await canonical_task_counts.refresh_user_canonical_task_counts(
        session,
        "demoted-admin",
    )
    assert changed == 1
    assert captured["user_ids"] == ["demoted-admin"]
    sql = str(session.execute.await_args.args[0])
    assert "task_shares" in sql
    assert "custom_benchmark_shares" in sql
    assert "custom_benchmarks" in sql
    assert "tasks.contributor_id" in sql


def test_fork_return_and_purge_triggers_cover_remaining_write_paths() -> None:
    """Fork return/undo and SQL triggers cover purge, delete, and return changes."""
    fork_src = (
        _REPO_ROOT
        / "services"
        / "api"
        / "src"
        / "ge_api"
        / "services"
        / "fork_run_returns.py"
    ).read_text()
    assert "_refresh_family(session, org, name)" in fork_src
    trig_src = (
        _REPO_ROOT
        / "services"
        / "api"
        / "migrations"
        / "versions"
        / "20261022_in_transaction_scores.py"
    ).read_text()
    assert "purged_at" in trig_src
    assert 'EVENTS = ("INSERT", "UPDATE", "DELETE")' in trig_src


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("team", "steps"), [(False, False), (True, False), (False, True)]
)
async def test_index_prepared_bundles_refreshes_canonical_member_readiness(
    monkeypatch: pytest.MonkeyPatch,
    team: bool,
    steps: bool,
) -> None:
    """Re-indexing an existing digest refreshes member readiness, and asks for its
    datasets' workflow modes only when its team tag or steps moved."""
    from ge_api.services import bundles, stored_dataset_rounds

    tid = uuid4()
    digest = "sha256:" + "a" * 64
    existing_task = SimpleNamespace(
        task_id=tid,
        org="o",
        name="t",
        digest=digest,
        tags=["prior"],
        review_metadata=None,
        runtime_verifier_environment_mode=None,
        runtime_has_explicit_steps=None,
        runtime_image_references=None,
        runtime_image_policy=None,
        runtime_index_revision=None,
    )
    existing_gate = SimpleNamespace(task_id=tid)
    drafted_res = MagicMock()
    drafted_res.tuples.return_value = []
    session = AsyncMock()
    session.add_all = Mock()
    session.execute.return_value = drafted_res
    session.scalars.side_effect = [
        [existing_task],
        *([[tid], [existing_task]] if team else []),
        [existing_gate],
    ]
    monkeypatch.setattr(bundles, "lock_task_identities", AsyncMock())
    monkeypatch.setattr(bundles, "org_refusals", AsyncMock(return_value=[]))
    monkeypatch.setattr(bundles, "resolve_taxonomies", AsyncMock(return_value=[]))
    lock = AsyncMock()
    monkeypatch.setattr(canonical_task_counts, "lock_task_writes", lock)
    readiness = AsyncMock(return_value=1)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_member_readiness", readiness
    )
    ask = AsyncMock()
    monkeypatch.setattr(stored_dataset_rounds, "ask_task_modes", ask)
    meta = SimpleNamespace(
        org="o",
        name="t",
        qualified_name="o/t",
        tags=["team-harness"] if team else [],
        review_metadata={},
        runtime_verifier_environment_mode="isolated",
        runtime_has_explicit_steps=steps,
        runtime_image_references=["python:3.12"],
        runtime_image_policy="prebuilt",
        runtime_index_revision=1,
        declared_limits=SimpleNamespace(retain=Mock()),
    )
    item = SimpleNamespace(
        digest=digest,
        metadata=meta,
        stored=SimpleNamespace(digest=digest, size_bytes=123),
        catalog_dataset_id=None,
    )
    out = await bundles.index_prepared_bundles(
        session,
        Principal(user_id="u1", role=Role.CONTRIBUTOR),
        [item],  # type: ignore[list-item]
    )
    assert len(out) == 1
    assert out[0].created is False
    readiness.assert_awaited_once_with(session, [tid])
    ask.assert_awaited_once_with(session, {tid} if team or steps else set())
    if team:
        lock.assert_awaited_once()
        assert lock.await_args is not None
        assert tid in lock.await_args.kwargs["tasks"]
        assert existing_task.tags == ["prior", "team-harness"]
    else:
        lock.assert_not_awaited()
        assert existing_task.tags == ["prior"]
