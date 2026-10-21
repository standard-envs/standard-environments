"""Live comparison payloads remain exact, authorized and replaceable under source
writes."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _trial
from test_sync_reads import (
    sync_enabled,  # noqa: F401 -- shared live replica identity fixture
)

from ge_api.db.tables import (
    ComparisonRead,
    CustomBenchmarkTask,
    SyncAuthorizationEpoch,
    SyncReadGrant,
    TrialMetricProjection,
    TrialReward,
)
from ge_api.services import comparison_reads
from ge_api.services.comparison_reads import (
    ComparisonSelection,
    comparison_document,
    prepare_comparison_once,
    register_comparisons,
    renew_comparisons,
)
from ge_api.services.sync_reads import authorization_epoch
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.identity import Principal, Role

pytestmark = pytest.mark.usefixtures("sync_enabled")

PRINCIPAL = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)


async def _seed(session):
    """Use launched exact slots and graded results, matching production score
    provenance."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _launch(session, benchmark, tasks, tasks)
    job, trial = await _trial(session, group, tasks[0], reward=0.25)
    await drain_score_queue(session)
    return benchmark, tasks[0], group, job, trial


async def _registered(session, benchmark):
    """Admit one default live request at the current permission epoch."""
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    allowed = await register_comparisons(
        session, PRINCIPAL, [selection], await authorization_epoch(session)
    )
    assert len(allowed) == 1
    await session.flush()
    row = await session.scalar(
        sa.select(ComparisonRead).where(
            ComparisonRead.request_key == selection.request_key()
        )
    )
    return selection, row


async def _ready(session, benchmark):
    """Publish an already authorized consistent page before a source change."""
    selection, row = await _registered(session, benchmark)
    row.document = {"version": 1, "marker": "published"}
    from ge_api.db.tables import ComparisonSourceVersion

    row.source_version = await session.scalar(
        sa.select(ComparisonSourceVersion.version).where(
            ComparisonSourceVersion.benchmark_id == benchmark.benchmark_id
        )
    )
    row.published_generation = row.generation
    row.state = "ready"
    row.dirty_since = None
    await session.flush()
    return selection, row


async def test_comparison_payload_matches_existing_page_and_selected_metrics(
    client, session, users
):
    """Ready payloads reuse the exact public response contracts and every scored
    trial."""
    benchmark, _task, _group, _job, _trial_row = await _seed(session)
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    doc = await comparison_document(session, PRINCIPAL, selection)
    page = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        headers=as_user(OWNER),
    )
    assert page.status_code == 200, page.text
    assert doc["page"] == page.json()
    assert doc["page"]["total"] == 1
    key = f"row:{doc['page']['items'][0]['configuration_id']}"
    ids = [item["trial_id"] for item in doc["page"]["items"][0]["evidence"]]
    metrics = await client.post(
        "/observability/trials", headers=as_user(OWNER), json={"trial_ids": ids}
    )
    assert metrics.status_code == 200, metrics.text
    assert doc["metrics"][key] == metrics.json()
    assert doc["benchmark"]["benchmark_id"] == str(benchmark.benchmark_id)
    child = f"{key}/run:{_group.group_id}"
    explicit = await comparison_document(
        session,
        PRINCIPAL,
        selection.model_copy(update={"candidate_ids": [child, "row:missing"]}),
    )
    assert list(explicit["metrics"]) == [child]
    assert explicit["metrics"][child] == metrics.json()


async def test_ordinary_grade_keeps_consistent_document_until_replaced(session, users):
    """Grade updates enqueue work without emptying the live page or changing
    authorization."""
    benchmark, _task, _group, _job, trial = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    previous, epoch = row.generation, row.authorization_epoch
    await session.execute(
        sa.update(TrialReward)
        .where(TrialReward.trial_id == trial.trial_id)
        .values(value=0.75)
    )
    await session.refresh(row)
    assert row.generation > previous
    assert row.published_generation == previous
    assert row.state == "ready" and row.document["marker"] == "published"
    assert await authorization_epoch(session) == epoch


@pytest.mark.parametrize(
    "kind", ["metric", "job", "job_stats", "membership", "task", "group"]
)
async def test_source_families_dirty_only_dependent_benchmarks(session, users, kind):
    """Data changes reach their dependent pages without rebuilding an unrelated
    benchmark."""
    benchmark, task, group, job, trial = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    other, _tasks = await _benchmark(session, 1)
    _other_selection, unaffected = await _ready(session, other)
    before, unrelated = row.generation, unaffected.generation
    if kind == "metric":
        session.add(
            TrialMetricProjection(
                trial_id=trial.trial_id,
                source_revision="revision",
                extractor_version=4,
                document={"metrics": {}},
            )
        )
    elif kind == "job":
        job.finished_at = datetime.now(UTC)
    elif kind == "job_stats":
        from ge_api.db.tables import Job

        result = await session.get(Job, job.job_id)
        result.n_total_trials += 1
    elif kind == "membership":
        await session.execute(
            sa.update(CustomBenchmarkTask)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
            .values(ordinal=3)
        )
    elif kind == "task":
        task.title = "Updated visible title"
    else:
        group.cancel_requested_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(row)
    await session.refresh(unaffected)
    assert row.generation > before
    assert unaffected.generation == unrelated
    assert row.document["marker"] == "published"


@pytest.mark.parametrize("kind", ["purge", "trial_delete", "deletion_started"])
async def test_source_removal_synchronously_clears_retained_payload(
    session, users, kind
):
    """Deletion and purge never leave a published copy waiting for asynchronous
    cleanup."""
    benchmark, _task, _group, job, trial = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    if kind == "purge":
        job.purged_at = datetime.now(UTC)
    elif kind == "trial_delete":
        await session.delete(trial)
    else:
        benchmark.deletion_started_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(row)
    assert row.document is None and row.state == "pending"


async def test_epoch_renewal_clears_instead_of_restamping_and_ignores_foreign_keys(
    session, users
):
    """A fresh grant cannot expose an aggregate calculated under an earlier
    permission epoch."""
    benchmark, *_rest = await _seed(session)
    selection, row = await _ready(session, benchmark)
    await session.execute(
        sa.update(SyncAuthorizationEpoch).values(
            version=SyncAuthorizationEpoch.version + 1
        )
    )
    renewed = await renew_comparisons(
        session,
        PRINCIPAL,
        [selection.request_key()],
        await authorization_epoch(session),
    )
    await session.flush()
    assert renewed and row.document is None and row.state == "pending"
    denied = await renew_comparisons(
        session,
        Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
        [selection.request_key()],
        await authorization_epoch(session),
    )
    assert denied == []


async def test_active_renewal_and_inactive_cleanup_are_bounded(session, users):
    """Mounted views renew cheaply while idle requests and their grants disappear."""
    benchmark, *_rest = await _seed(session)
    selection, row = await _ready(session, benchmark)
    row.renewed_at = datetime.now(UTC) - timedelta(minutes=9)
    await session.flush()
    await renew_comparisons(
        session,
        PRINCIPAL,
        [selection.request_key()],
        await authorization_epoch(session),
    )
    await session.flush()
    assert row.renewed_at > datetime.now(UTC) - timedelta(seconds=5)
    row.renewed_at = datetime.now(UTC) - timedelta(minutes=11)
    await session.flush()
    await comparison_reads._clean_requests(session, datetime.now(UTC))
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(SyncReadGrant)
            .where(SyncReadGrant.resource_kind == "comparison")
        )
        == 0
    )


async def test_worker_publishes_atomically_and_dirty_lease_never_wins(
    session, users, monkeypatch
):
    """A source change during computation cannot overwrite the newer pending
    generation."""
    benchmark, *_rest = await _seed(session)
    _selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )
    resolver = AsyncMock(return_value=PRINCIPAL)
    assert await prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.state == "ready" and row.published_generation == row.generation
    old = row.document
    await session.execute(
        sa.update(ComparisonRead).values(
            generation=ComparisonRead.generation + 1, available_at=datetime.now(UTC)
        )
    )

    async def racing(source, principal, selection, **_kwargs):
        """Advance the data generation after the worker has captured its lease."""
        await source.execute(
            sa.update(ComparisonRead).values(generation=ComparisonRead.generation + 1)
        )
        await source.commit()
        return {"version": 1, "marker": "stale-writer"}

    monkeypatch.setattr(comparison_reads, "comparison_document", racing)
    assert await prepare_comparison_once(factory, resolver)
    await session.refresh(row)
    assert row.document == old
    assert row.generation > row.published_generation
    assert row.lease_id is None


async def test_bridge_registers_and_renews_without_scoring(
    client, session, users, monkeypatch
):
    """Authorization and mounted renewal never run the expensive aggregate reader."""
    benchmark, *_rest = await _seed(session)
    compute = AsyncMock(side_effect=AssertionError("authorization cannot score"))
    monkeypatch.setattr(comparison_reads, "comparison_document", compute)
    token = (await client.post("/sync/token", headers=as_user(OWNER))).json()["token"]
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    response = await client.post(
        "/sync/authorize",
        headers={"authorization": f"Bearer {token}"},
        json={"comparisons": [selection.model_dump(mode="json", by_alias=True)]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["comparisons"][0]["request_key"] == selection.request_key()
    response = await client.post(
        "/sync/comparisons/renew",
        headers=as_user(OWNER),
        json={"requestKeys": [selection.request_key()]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"renewed": [selection.request_key()]}
    compute.assert_not_awaited()


async def test_admission_and_selection_size_limits_preserve_cold_fallback(
    session, users
):
    """Excess registered viewports are refused without unbounded queued work."""
    benchmark, *_rest = await _seed(session)
    count = comparison_reads.MAX_REQUESTS_PER_USER
    admitted = await register_comparisons(
        session,
        PRINCIPAL,
        [
            ComparisonSelection(benchmark_id=benchmark.benchmark_id, offset=i * 50)
            for i in range(count + 1)
        ],
        await authorization_epoch(session),
    )
    assert len(admitted) == count
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
        == count
    )
    assert (
        ComparisonSelection(
            benchmark_id=benchmark.benchmark_id, candidate_ids=["b", "a", "a"]
        )
        .request_key()
        .endswith('["a","b"]]')
    )
    with pytest.raises(ValueError):
        ComparisonSelection(
            benchmark_id=benchmark.benchmark_id, candidate_ids=["x"] * 9
        )


async def test_deleted_and_unreadable_benchmark_cannot_register_or_publish(
    session, users
):
    """Benchmark ownership alone cannot admit a deleting source or a foreign viewer."""
    benchmark, *_rest = await _seed(session)
    selection = ComparisonSelection(benchmark_id=benchmark.benchmark_id)
    assert (
        await register_comparisons(
            session,
            Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
            [selection],
            await authorization_epoch(session),
        )
        == []
    )
    benchmark.deletion_started_at = datetime.now(UTC)
    await session.flush()
    assert (
        await register_comparisons(
            session, PRINCIPAL, [selection], await authorization_epoch(session)
        )
        == []
    )
    with pytest.raises(comparison_reads.CustomBenchmarkNotFound):
        await comparison_document(session, PRINCIPAL, selection)


async def test_epoch_change_during_worker_build_never_publishes_old_authority(
    session, users, monkeypatch
):
    """The publication compare-and-swap includes the live permission epoch."""
    benchmark, *_rest = await _seed(session)
    _selection, row = await _registered(session, benchmark)
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=False,
        join_transaction_mode="create_savepoint",
    )

    async def racing(source, principal, selection, **_kwargs):
        """Change authority after the compute lease has captured its epoch."""
        await source.execute(
            sa.update(SyncAuthorizationEpoch).values(
                version=SyncAuthorizationEpoch.version + 1
            )
        )
        await source.commit()
        return {"version": 1, "marker": "old-authority"}

    monkeypatch.setattr(comparison_reads, "comparison_document", racing)
    assert await prepare_comparison_once(factory, AsyncMock(return_value=PRINCIPAL))
    await session.refresh(row)
    assert row.document is None and row.state == "pending"
    assert row.published_generation == 0


async def test_saved_group_exact_page_matches_existing_authoritative_response(
    client, session, users
):
    """Prepared explicit comparisons preserve partitions, incomplete evidence and
    totals."""
    from leaderboard_groups_support import comparison_document as group_document
    from leaderboard_groups_support import seed_comparison_evidence
    from test_leaderboard_groups import _save, _settings

    benchmark, _versions, _runs = await seed_comparison_evidence(session)
    settings = await _settings(client, benchmark)
    group = group_document(settings)
    assert (await _save(client, benchmark, settings, group)).status_code == 200
    selection = ComparisonSelection(
        benchmark_id=benchmark.benchmark_id, group_id=group["group_id"]
    )
    document = await comparison_document(session, PRINCIPAL, selection)
    response = await client.get(
        f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard",
        params={"group_id": group["group_id"]},
        headers=as_user(OWNER),
    )
    assert response.status_code == 200, response.text
    assert document["page"] == response.json()
    assert document["page"]["total"] == 2
    assert all(
        item["trial_id"]
        in document["metrics"][
            f"row:{document['page']['items'][0]['configuration_id']}"
        ]["trials"]
        for item in document["page"]["items"][0]["evidence"]
    )


async def test_regrade_parent_job_and_old_new_task_dependencies_dirty(session, users):
    """Lineage ancestors and moved trial associations invalidate both dependency
    sets."""
    from ge_api.db.tables import JobSubmission, Trial

    benchmark, task, _group, job, trial = await _seed(session)
    other, other_task, _other_group, _other_job, _other_trial = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    _other_selection, target = await _ready(session, other)
    original, second = row.generation, target.generation
    await session.execute(
        sa.update(Trial)
        .where(Trial.trial_id == trial.trial_id)
        .values(task_id=other_task.task_id, task_digest=other_task.digest)
    )
    await session.refresh(row)
    await session.refresh(target)
    assert row.generation > original and target.generation > second
    # This upstream job has no own task or trial: its child reaches the score's task.
    root = JobSubmission(
        kind=job.kind,
        status=job.status,
        environment=job.environment,
        submitted_by=OWNER,
        harbor_job_config={},
    )
    session.add(root)
    await session.flush()
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == job.job_id)
        .values(source_agent_job_id=root.job_id)
    )
    await session.refresh(target)
    prior = target.generation
    root.finished_at = datetime.now(UTC)
    await session.flush()
    await session.refresh(target)
    assert target.generation > prior


async def test_active_failed_rebuild_expires_old_payload(session, users):
    """A long failing refresh cannot retain a supposedly live page forever."""
    benchmark, *_rest = await _seed(session)
    _selection, row = await _ready(session, benchmark)
    row.generation += 1
    row.dirty_since = datetime.now(UTC) - timedelta(minutes=11)
    await session.flush()
    await comparison_reads._clean_requests(session, datetime.now(UTC))
    await session.refresh(row)
    assert row.document is None


async def test_failed_rebuild_renewal_keeps_published_page_until_stale_cutoff(
    session, users
):
    """Retrying exhausted ordinary work retains the authorized last consistent page."""
    benchmark, *_rest = await _seed(session)
    selection, row = await _ready(session, benchmark)
    row.generation += 1
    row.attempts = comparison_reads.MAX_ATTEMPTS
    row.available_at = datetime.now(UTC) - timedelta(seconds=1)
    row.dirty_since = datetime.now(UTC)
    row.updated_at = datetime.now(UTC) - timedelta(hours=1)
    await session.flush()
    await renew_comparisons(
        session,
        PRINCIPAL,
        [selection.request_key()],
        await authorization_epoch(session),
    )
    await session.flush()
    assert row.document["marker"] == "published" and row.state == "ready"
    assert row.attempts == 0


@pytest.mark.parametrize("existing_comparison", [False, True])
async def test_existing_publication_upgrade_is_repeatable_and_column_scoped(
    session, existing_comparison
):
    """Upgrade comparison columns without bootstrap or dropping other tables."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "infra" / "zero" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("comparison_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # A predefined non-superuser proves column grants without requiring CREATEROLE;
    # the session transaction rolls back its grants in this isolated test database.
    runtime_user = "pg_signal_backend"
    assert not await session.scalar(
        sa.text("SELECT rolsuper FROM pg_roles WHERE rolname=:role"),
        {"role": runtime_user},
    )
    published_columns = {
        "snapshot_id",
        "user_id",
        "benchmark_id",
        "request_key",
        "source_version",
        "generation",
        "published_generation",
        "authorization_epoch",
        "state",
        "document",
        "updated_at",
    }
    if existing_comparison:
        previous_columns = ",".join(sorted(published_columns - {"source_version"}))
        await session.execute(
            sa.text(
                f"GRANT SELECT ({previous_columns}) ON comparison_reads "
                f'TO "{runtime_user}"'
            )
        )
    assert not await session.scalar(
        sa.text(
            "SELECT has_column_privilege(:role, 'comparison_reads', "
            "'source_version', 'SELECT')"
        ),
        {"role": runtime_user},
    )
    sql = module.bootstrap_sql(runtime_user, "unused", upgrade_comparisons=True)
    assert "REPLICATION" not in sql and "set_sync_authorization_enabled" not in sql
    await session.execute(
        sa.text(
            "CREATE PUBLICATION ge_zero_display FOR TABLE sync_read_grants"
            + (
                ", comparison_reads (snapshot_id,user_id,benchmark_id,request_key,"
                "generation,published_generation,authorization_epoch,state,document,updated_at)"
                if existing_comparison
                else ""
            )
        )
    )
    connection = await session.connection()
    raw = await connection.get_raw_connection()
    statements = sql.replace("BEGIN;", "").replace("COMMIT;", "")
    await raw.driver_connection.execute(statements)
    await raw.driver_connection.execute(statements)
    columns = await session.scalar(
        sa.text(
            "SELECT attnames FROM pg_publication_tables "
            "WHERE pubname='ge_zero_display' AND tablename='comparison_reads'"
        )
    )
    tables = await session.scalars(
        sa.text(
            "SELECT tablename FROM pg_publication_tables "
            "WHERE pubname='ge_zero_display'"
        )
    )
    assert set(tables) == {"sync_read_grants", "comparison_reads"}
    assert set(columns) == published_columns
    privileges = dict(
        (
            await session.execute(
                sa.text(
                    "SELECT column_name, has_column_privilege("
                    ":role, 'comparison_reads', column_name, 'SELECT') "
                    "FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name='comparison_reads'"
                ),
                {"role": runtime_user},
            )
        ).all()
    )
    assert {
        column for column, allowed in privileges.items() if allowed
    } == published_columns


async def test_benchmark_delete_cascades_payload_and_cleanup_removes_orphan_grant(
    session, users
):
    """A deleted collection leaves neither a derived payload nor a permanent grant."""
    benchmark, _tasks = await _benchmark(session, 0)
    _selection, row = await _ready(session, benchmark)
    snapshot_id = row.snapshot_id
    await session.delete(benchmark)
    await session.flush()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ComparisonRead))
        == 0
    )
    await comparison_reads._clean_requests(session, datetime.now(UTC))
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(SyncReadGrant)
            .where(SyncReadGrant.resource_id == snapshot_id)
        )
        == 0
    )
