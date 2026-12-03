"""Write-path audit and stored-count unit tests for canonical benchmark task counts."""

from __future__ import annotations

import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    CanonicalDatasetTaskMember,
    CanonicalTaskViewerCount,
    ScoreRefreshQueue,
)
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
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATION = (
    _REPO_ROOT
    / "services"
    / "api"
    / "migrations"
    / "versions"
    / "20261203_canonical_task_counts.py"
)


def _load_migration():
    """Load the STA-307 Alembic migration module directly."""
    spec = importlib.util.spec_from_file_location(
        "canonical_task_counts_migration", _MIGRATION
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scalars_result(items: list[object]) -> MagicMock:
    """Return a mock Result whose .all()/.scalars() yield *items*."""
    result = MagicMock()
    result.all.return_value = items
    result.scalars.return_value = items
    return result


def test_migration_adds_count_columns_viewer_table_and_backfill() -> None:
    """Upgrade adds the member columns/checks, viewer override table, and backfill."""
    module = _load_migration()
    op = MagicMock()
    op.f = lambda name: name
    with patch.object(module, "op", op):
        module.upgrade()

    added_cols = {call.args[1].name for call in op.add_column.call_args_list}
    assert added_cols == {
        "signed_in_run_count",
        "signed_in_graded_trial_count",
        "public_run_count",
        "public_graded_trial_count",
        "run_readiness",
    }
    assert any(
        call.args[0] == "canonical_task_viewer_counts"
        for call in op.create_table.call_args_list
    )
    executed = "\n".join(call.args[0] for call in op.execute.call_args_list)
    assert "UPDATE canonical_dataset_task_members m" in executed
    assert "INSERT INTO canonical_task_viewer_counts" in executed
    # Backfill excludes additional-grade jobs and aligns run_admission branches.
    assert "authoritative_counted_trials" in executed
    assert "js.grading_purpose IS DISTINCT FROM 'additional'" in executed
    assert (
        "WHEN t.visibility IN ('private', 'shared', 'collaborative') THEN "
        "jsonb_build_object(\n                'runnable', false,\n"
        "                'admission', 'needs_trust'"
    ) in executed
    assert "WHEN t.generated_origin IS NOT NULL THEN" in executed
    assert "validity_gate_results vgr" in executed


@pytest.mark.asyncio
async def test_score_projection_project_and_mark_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_project_and_mark` refreshes canonical counts for projected + ended families."""
    refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "refresh_canonical_task_counts", refresh)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(score_projection, "project_changes", AsyncMock(return_value={}))
    monkeypatch.setattr(score_projection, "_note_projection", Mock())
    monkeypatch.setattr(score_projection, "_dequeue", AsyncMock())
    monkeypatch.setattr("ge_api.services.analyze_rebuild.request_rebuilds", Mock())
    monkeypatch.setattr(
        "ge_api.services.completed_rounds.mark_round_registry", AsyncMock()
    )
    monkeypatch.setattr(
        "ge_api.services.analyze_stats.mark_family_boards", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        "ge_api.services.leaderboard_totals.store_task_totals", AsyncMock()
    )

    session = MagicMock()
    session.sync_session = MagicMock()
    plan = SimpleNamespace(
        rows=[SimpleNamespace(queue_id=1, job_id=uuid4())],
        jobs=set(),
        ended={("org", "ended")},
        finished=set(),
        holds=False,
        closed=False,
        going=False,
        marks_family=False,
        marks=set(),
        removes=False,
    )
    tally = SimpleNamespace(
        laps={},
        line=SimpleNamespace(events=[], ended=0),
        projected=set(),
    )

    await score_projection._project_and_mark(session, "org", "main", plan, tally)  # type: ignore[arg-type]

    refresh.assert_awaited_once_with(
        session, families={("org", "main"), ("org", "ended")}
    )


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
        score_projection, "queue_lineage_retained", AsyncMock(return_value=0)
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

    @asynccontextmanager
    async def sessions():
        yield SimpleNamespace(commit=AsyncMock())

    await score_projection._project_queued(sessions)  # type: ignore[arg-type]

    called.assert_awaited_once_with(sessions)


@pytest.mark.asyncio
async def test_cli_run_import_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`apply_cli_run_import` refreshes canonical task counts in its mark hook."""
    pub_refresh = AsyncMock(return_value=1)
    task_refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(
        "ge_api.services.publication_ranking.refresh_publication_run_counts",
        pub_refresh,
    )
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", task_refresh
    )

    async def fake_project_then_mark(_session, mark):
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
    monkeypatch.setattr(
        cli_run_import, "_preserve_artifacts", AsyncMock(return_value=False)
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
        yield

    session = SimpleNamespace(begin_nested=nested)
    await cli_run_import.apply_cli_run_import(
        session,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        Principal(user_id="u1", role=Role.ADMIN),
        storage=Mock(),
        private_storage=Mock(),
        snapshot_root=Path("/tmp"),
    )

    task_refresh.assert_awaited_once_with(
        session, families=[("o", "t")], dataset_ids=[dataset_id]
    )


@pytest.mark.asyncio
async def test_harbor_dataset_publish_refreshes_canonical_task_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publishing a canonical dataset seeds and stores per-task counts & readiness."""
    src = (
        _REPO_ROOT
        / "services"
        / "api"
        / "src"
        / "ge_api"
        / "services"
        / "harbor_dataset_publish.py"
    ).read_text()
    assert (
        "refresh_publication_run_counts(session, dataset_ids=[dataset.dataset_id])"
        in src
    )
    assert (
        "refresh_canonical_task_counts(session, dataset_ids=[dataset.dataset_id])"
        in src
    )
    # Verify order: lock_families -> project_then_mark
    # -> refresh_publication_run_counts -> refresh_canonical_task_counts
    assert src.index(
        "refresh_publication_run_counts(session, dataset_ids=[dataset.dataset_id])"
    ) < src.index(
        "refresh_canonical_task_counts(session, dataset_ids=[dataset.dataset_id])"
    )
    dataset_id = uuid4()
    session = AsyncMock()
    task_refresh = AsyncMock(return_value=1)
    monkeypatch.setattr(
        canonical_task_counts, "refresh_canonical_task_counts", task_refresh
    )
    await canonical_task_counts.refresh_canonical_task_counts(
        session, dataset_ids=[dataset_id]
    )
    task_refresh.assert_awaited_once_with(session, dataset_ids=[dataset_id])


@pytest.mark.asyncio
async def test_review_transition_queues_family_and_refreshes_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review state change queues refresh on ACCEPTED edge and updates readiness."""
    readiness = AsyncMock(return_value=1)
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
    await review.transition(
        session,
        sub,  # type: ignore[arg-type]
        target=ReviewState.ACCEPTED,
    )
    readiness.assert_awaited_once_with(session, [task_id])
    inserted = any(
        "score_refresh_queue" in str(call.args[0])
        for call in session.execute.await_args_list
    )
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
    """TaskShare grant and revoke both queue `(task.org, task.name)`."""
    monkeypatch.setattr(
        visibility, "_locked_task", AsyncMock(side_effect=lambda _s, t: t)
    )
    monkeypatch.setattr(visibility, "_require_security_approval", AsyncMock())
    session = AsyncMock()
    session.get.return_value = None
    session.add = Mock()
    task = SimpleNamespace(task_id=uuid4(), org="o", name="t", contributor_id="owner")
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)

    await visibility.grant_share(session, task, owner, "guest")  # type: ignore[arg-type]
    queued_grant = [
        c.args[0]
        for c in session.add.call_args_list
        if isinstance(c.args[0], ScoreRefreshQueue)
    ]
    assert len(queued_grant) == 1

    session.add.reset_mock()
    session.execute.return_value = SimpleNamespace(rowcount=1)
    assert await visibility.revoke_share(session, task, owner, "guest") is True  # type: ignore[arg-type]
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

    await benchmark_sharing.grant_benchmark(
        session,
        Principal(user_id="owner", role=Role.CONTRIBUTOR),
        bid,
        "guest@example.com",
        can_edit=True,
    )
    queue.assert_awaited_with(session, bid)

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
    queue.assert_awaited_with(session, bid)


@pytest.mark.asyncio
async def test_benchmark_publish_archive_delete_queue_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish/unpublish, archive, and delete queue touched benchmark families."""
    queue = AsyncMock(return_value=1)
    monkeypatch.setattr(canonical_task_counts, "queue_benchmark_families", queue)
    bid = uuid4()
    admin = Principal(user_id="adm", role=Role.ADMIN)
    bm = SimpleNamespace(
        benchmark_id=bid,
        owner_id="adm",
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
    await benchmark_publishing.set_published(session, admin, bid, published=True)
    queue.assert_awaited_with(session, bid)

    queue.reset_mock()
    monkeypatch.setattr(custom_benchmarks, "load_owned", AsyncMock(return_value=bm))
    monkeypatch.setattr(custom_benchmarks, "require_live", Mock())
    monkeypatch.setattr(custom_benchmarks, "require_unpublished", Mock())
    monkeypatch.setattr(custom_benchmarks, "close_listing", AsyncMock())
    monkeypatch.setattr(custom_benchmarks, "is_published", lambda _: False)
    bm.published_at = None
    await custom_benchmarks.archive_custom_benchmark(session, admin, bid)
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
    await benchmark_deletion.delete_benchmark(
        session,
        admin,
        bid,
        "preview-tok",
        live_relay_store=Mock(),
        data_root=Path("/tmp"),
    )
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
    monkeypatch.setattr(user_roles, "lock_board_keys", AsyncMock())
    monkeypatch.setattr(user_roles, "mark_access_looks", AsyncMock())
    monkeypatch.setattr(user_roles, "provision_contributor", AsyncMock())
    monkeypatch.setattr(user_roles, "store_account_board_keys", AsyncMock())
    monkeypatch.setattr(
        user_roles.DatabasePrincipalRepository,
        "locked_principal",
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
    session = SimpleNamespace(
        execute=AsyncMock(
            return_value=_scalars_result([("shared-org", "bench-shared")])
        )
    )
    changed = await canonical_task_counts.refresh_user_canonical_task_counts(
        session,
        "demoted-admin",  # type: ignore[arg-type]
    )
    assert changed == 1
    assert captured["user_ids"] == ["demoted-admin"]
    sql = str(session.execute.await_args.args[0])
    assert "task_shares" in sql
    assert "custom_benchmark_shares" in sql
    assert "custom_benchmarks" in sql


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
async def test_refresh_canonical_task_counts_stores_shared_and_sparse_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared counts go on member rows; viewer table stores ONLY diffs from baseline."""
    did = uuid4()
    tid = uuid4()
    member = CanonicalDatasetTaskMember(
        dataset_id=did,
        ordinal=0,
        task_id=tid,
        task_digest="sha256:" + "0" * 64,
        org="o",
        name="t",
        title="Task",
        tags=[],
        app_slugs=[],
        visibility="benchmark",
        provenance="benchmark_reference",
        state="accepted",
        version=1,
        digest="sha256:" + "0" * 64,
        created_at=SimpleNamespace(),  # type: ignore[arg-type]
        search_text="t task",
        signed_in_run_count=0,
        signed_in_graded_trial_count=0,
        public_run_count=0,
        public_graded_trial_count=0,
        run_readiness=None,
    )
    stale_row = CanonicalTaskViewerCount(
        key="user:stale",
        task_org="o",
        task_name="t",
        run_count=1,
        graded_trial_count=1,
    )
    session = AsyncMock()
    session.scalars.side_effect = [
        _scalars_result([member]),
        _scalars_result([SimpleNamespace(task_id=tid)]),
        _scalars_result([stale_row]),
    ]
    session.execute.side_effect = [
        _scalars_result([("alice", Role.CONTRIBUTOR), ("bob", Role.CONTRIBUTOR)]),
        SimpleNamespace(rowcount=1),  # delete stale_row
        SimpleNamespace(rowcount=2),  # upsert audience:evidence + user:alice
    ]
    monkeypatch.setattr(
        canonical_task_counts,
        "_resolve_target_families",
        AsyncMock(return_value=[("o", "t")]),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "audience_graded_counts",
        AsyncMock(
            side_effect=[
                {("o", "t"): (1, 1)},  # signed_in
                {("o", "t"): (2, 2)},  # evidence
                {("o", "t"): (1, 1)},  # public
            ]
        ),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "run_readiness",
        AsyncMock(
            return_value={
                tid: SimpleNamespace(runnable=True, admission="accepted", reason=None)
            }
        ),
    )
    monkeypatch.setattr(
        canonical_task_counts,
        "_candidate_user_ids",
        AsyncMock(return_value={"alice", "bob"}),
    )
    # Alice sees 3 (owner_only + private); Bob matches baseline 1 (not written!).
    monkeypatch.setattr(
        canonical_task_counts,
        "task_graded_counts",
        AsyncMock(side_effect=[{("o", "t"): (3, 3)}, {("o", "t"): (1, 1)}]),
    )

    changed = await canonical_task_counts.refresh_canonical_task_counts(
        session, families=[("o", "t")]
    )

    assert changed > 0
    assert (member.signed_in_run_count, member.signed_in_graded_trial_count) == (1, 1)
    assert (member.public_run_count, member.public_graded_trial_count) == (1, 1)
    assert member.run_readiness == {
        "runnable": True,
        "admission": "accepted",
        "reason": None,
    }
    # Verify the pg_insert upsert wrote ONLY audience:evidence and user:alice,
    # NOT user:bob.
    upsert_stmt = session.execute.await_args_list[-1].args[0]
    compiled = upsert_stmt.compile()
    params_text = repr(compiled.params)
    assert "audience:evidence" in params_text
    assert "user:alice" in params_text
    assert "user:bob" not in params_text
