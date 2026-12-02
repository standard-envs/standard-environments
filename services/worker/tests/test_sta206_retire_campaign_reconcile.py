"""Unit and PostgreSQL tests for STA-206 retiring the campaign-reconcile timer row."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetPublication,
    ComparisonOrigin,
    ComparisonVerdict,
    Dataset,
    Job,
    JobSubmission,
    RunGroup,
    Task,
    Trial,
)
from ge_api.services import campaign_reconcile
from ge_api.services.campaign_expiry import ABANDONED_AFTER
from ge_api.services.worker_wakes import worker_wakes
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker import main as worker_main
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.schedules import Kind, housekeeping
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def _compile(statement) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL literal bindings."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def test_campaign_reconcile_row_retired_across_deployments() -> None:
    """`campaign-reconcile` is removed while service entry points stay callable."""
    unconditional = housekeeping(
        WorkerSettings(
            secret_gc_interval_seconds=0,
            usage_close_enabled=False,
            harness_release_sync_interval_seconds=0,
            reconcile_interval_seconds=0,
        )
    )
    full = housekeeping(
        WorkerSettings(
            reconcile_interval_seconds=300,
            plugin_trigger_project="proj-1",
            usage_close_enabled=True,
        ),
        review_runners=True,
    )

    assert len(unconditional) == 2
    assert "campaign-reconcile" not in {row.schedule_id for row in full}
    assert "reconcile_campaigns" not in {row.method for row in full}
    remote = next(row for row in full if row.schedule_id == "remote-lane-reconcile")
    assert remote.kind == Kind.OWN_EVENT | Kind.OUTSIDE_SYSTEM
    assert "campaign" in remote.reason.lower()
    for method in ("reconcile_campaigns", "reconcile_campaigns_residual"):
        assert inspect.iscoroutinefunction(getattr(JobService, method))


async def test_residual_campaign_reconcile_short_circuits_idle_with_single_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle residual campaign checks use one EXISTS query and commit nothing."""
    queries: list[str] = []
    session = AsyncMock()

    async def scalar(statement):
        """Record the idle EXISTS check and return False."""
        queries.append(_compile(statement))
        return False

    session.scalar = scalar

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    reconcile_mock = AsyncMock()
    comparisons_mock = AsyncMock()
    monkeypatch.setattr(worker_service, "reconcile_campaigns", reconcile_mock)
    monkeypatch.setattr(worker_service, "reconcile_comparisons", comparisons_mock)

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions  # type: ignore[assignment]

    assert await service.reconcile_campaigns_residual() == 0
    assert len(queries) == 1
    sql = queries[0]
    assert sql.count("EXISTS (SELECT") >= 7
    assert "campaigns.status = 'starting'" in sql
    assert "campaign_tasks.group_id IS NULL" in sql
    assert " OR " in sql
    reconcile_mock.assert_not_awaited()
    comparisons_mock.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_has_pending_campaign_work_builds_seven_independent_or_predicates() -> (
    None
):
    """`has_pending_campaign_work` builds all 7 OR EXISTS arms covering all statuses."""
    seen: list[object] = []
    session = AsyncMock()

    async def scalar(statement):
        """Capture the SQLAlchemy statement and simulate pending work."""
        seen.append(statement)
        return True

    session.scalar = scalar
    assert await campaign_reconcile.has_pending_campaign_work(session) is True
    assert len(seen) == 1
    stmt = seen[0]
    or_expr = stmt.selected_columns[0]  # type: ignore[attr-defined]
    arms = [_compile(sa_arm) for sa_arm in or_expr.clauses]
    assert len(arms) == 7
    # 1. Live filling/open or complete-unpublished campaigns
    assert "campaigns.status IN ('filling', 'open')" in arms[0]
    assert "campaigns.status = 'complete' AND campaigns.published_at IS NULL" in arms[0]
    # 2. Stale cells across ANY campaign status (including ended/published)
    assert "campaign_tasks.state IN ('claimed', 'running')" in arms[1]
    assert "campaign_tasks.state = 'finished'" in arms[1]
    assert "score_refresh_queue.job_id = campaign_tasks.job_id" in arms[1]
    assert "campaigns.status" not in arms[1]
    # 3. Deleted-trial carried tiles (`group_id IS NULL` & `trial_id IS NULL`)
    assert "campaign_tasks.group_id IS NULL" in arms[2]
    assert "campaign_tasks.trial_id IS NULL" in arms[2]
    # 4. Lost carries (`lost_carries()` without status filter)
    assert "trial_outcomes" in arms[3]
    assert "campaigns.status" not in arms[3]
    # 5. Settled comparisons missing ComparisonVerdict
    assert "run_groups.comparison_id IS NOT NULL" in arms[4]
    assert "comparison_verdicts.comparison_id = run_groups.comparison_id" in arms[4]
    # 6-7. Overdue starting reservations and unbound claims past ABANDONED_AFTER
    assert "campaigns.status = 'starting'" in arms[5]
    assert "campaigns.created_at <=" in arms[5]
    assert "campaign_tasks.group_id IS NULL" in arms[6]
    assert "campaign_tasks.claimed_at <=" in arms[6]


async def test_residual_campaign_reconcile_runs_expiries_and_comparisons_when_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-idle residual passes run full repair, expiry fallback, and comparisons."""
    calls: list[str] = []
    session = AsyncMock()

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    async def fake_reconcile(_session) -> int:
        """Record campaign reconcile invocation."""
        calls.append("reconcile_campaigns")
        return 2

    async def fake_comparisons(_session) -> int:
        """Record residual comparison measurement execution."""
        calls.append("reconcile_comparisons")
        return 1

    monkeypatch.setattr(
        worker_service, "has_pending_campaign_work", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(worker_service, "reconcile_campaigns", fake_reconcile)
    monkeypatch.setattr(worker_service, "reconcile_comparisons", fake_comparisons)

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions  # type: ignore[assignment]

    assert await service.reconcile_campaigns_residual() == 2
    assert calls == ["reconcile_campaigns", "reconcile_comparisons"]


async def test_reconcile_steps_run_campaigns_before_remote_lanes() -> None:
    """Campaign recovery runs before remote provider scans and isolates failures."""
    ran: list[str] = []
    service = AsyncMock()
    service.mark_revoked_runs.side_effect = lambda: (
        ran.append("local_recovery") or ([], [])
    )
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.wake_gateway_sync_asks.side_effect = lambda: (
        ran.append("gateway_sync_asks") or 1
    )
    service.recover_image_build_progress.side_effect = lambda: (
        ran.append("image_build_progress") or 2
    )
    service.reconcile_remote_lanes.side_effect = lambda: ran.append("remote_lanes") or 3

    async def fail_campaigns() -> int:
        """Simulate a residual campaign reconcile failure."""
        ran.append("campaigns")
        raise RuntimeError("campaigns down")

    service.reconcile_campaigns_residual.side_effect = fail_campaigns
    service.prepare_human_reviews.side_effect = lambda: ran.append("human_reviews") or 4

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)

    total = await activities.reconcile_remote_lanes()

    assert ran == [
        "gateway_sync_asks",
        "local_recovery",
        "image_build_progress",
        "campaigns",
        "remote_lanes",
        "human_reviews",
    ]
    assert total == 10


async def test_reconcile_campaigns_at_start_uses_failure_only_backoff() -> None:
    """Startup pass does not sleep on success and backs off only on failure."""
    service = AsyncMock()
    service.reconcile_campaigns.return_value = 1
    no_sleep = AsyncMock()

    await worker_main._reconcile_campaigns_at_start(service, sleep=no_sleep)
    service.reconcile_campaigns.assert_awaited_once_with()
    no_sleep.assert_not_awaited()

    delays: list[float] = []
    service.reconcile_campaigns.reset_mock()
    service.reconcile_campaigns.side_effect = [
        RuntimeError("transient 1"),
        RuntimeError("transient 2"),
        3,
    ]

    async def record_sleep(delay: float) -> None:
        """Record each failure-backoff delay without sleeping."""
        delays.append(delay)

    await worker_main._reconcile_campaigns_at_start(service, sleep=record_sleep)
    assert delays == [worker_main._backoff_delay(0), worker_main._backoff_delay(1)]
    assert delays == [5, 10]
    assert service.reconcile_campaigns.await_count == 3


async def _seed_campaign_gate_world(session) -> SimpleNamespace:
    """Seed an idle published/ended campaign pair with a RunGroup and JobSubmission."""
    now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    user = "dev-contributor"
    dataset = Dataset(
        dataset_id=uuid4(),
        name="sta206-gate",
        org="org",
        version="1.0.0",
        content_hash="sha256:" + "a" * 64,
        task_count=3,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name="sta206-gate",
            version="1.0.0",
            source_revision_kind="opaque",
            source_revision_value="sta206-rev",
            manifest_digest="sha256:" + "b" * 64,
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="0.4.1",
            converter_mapping_digest="sha256:" + "c" * 64,
            harbor_version="1.2.3",
            source_upstream="urn:sta206:gate",
            license_expression="UNKNOWN",
            notices=[],
            created_by="dev-admin",
        )
    )
    await session.flush()
    setup_fields = {
        "started_by": user,
        "setup": {},
        "harness": "codex",
        "provider": "openai",
        "model": "gpt-5.4-mini",
        "task_total": 3,
    }
    settled = Campaign(
        dataset_id=dataset.dataset_id,
        status="complete",
        harness_version="0.155.0",
        published_at=now,
        **setup_fields,
    )
    ended = Campaign(
        dataset_id=dataset.dataset_id,
        status="ended",
        harness_version="0.156.0",
        ended_at=now,
        **setup_fields,
    )
    group = RunGroup(
        dataset_id=dataset.dataset_id,
        dataset_manifest_digest="sha256:" + "b" * 64,
        submitted_by=user,
        idempotency_key=f"sta206-{uuid4()}",
        request_digest="sha256:" + "c" * 64,
        task_set_digest="sha256:" + "d" * 64,
        n_attempts=1,
        selected_task_count=1,
        target_count=1,
        retry_max_retries=0,
        retry_spend_ceiling_usd=0,
        planned_trial_count=1,
        environment="local",
    )
    job = JobSubmission(submitted_by=user, status=RunStatus.FAILED)
    session.add_all([settled, ended, group, job])
    await session.flush()
    return SimpleNamespace(
        now=now,
        user=user,
        dataset=dataset,
        setup_fields=setup_fields,
        settled=settled,
        ended=ended,
        group=group,
        job=job,
    )


async def test_pg_gate_trips_for_live_and_unpublished_campaigns(session, users) -> None:
    """Open, filling, and complete-unpublished campaigns trip the PostgreSQL gate."""
    world = await _seed_campaign_gate_world(session)
    assert await campaign_reconcile.has_pending_campaign_work(session) is False

    for status in ("filling", "open", "complete"):
        world.settled.status = status
        world.settled.published_at = None
        await session.flush()
        assert await campaign_reconcile.has_pending_campaign_work(session) is True

    world.settled.published_at = world.now
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False


async def test_pg_gate_trips_for_ended_stale_cell_and_deleted_carry(
    session, users
) -> None:
    """Stale cells and deleted-trial carries on ended campaigns trip the PG gate."""
    world = await _seed_campaign_gate_world(session)
    stale = CampaignTask(
        campaign_id=world.ended.campaign_id,
        task_id=uuid4(),
        ordinal=0,
        task_name="org/task0",
        state="claimed",
        contributor_user_id=world.user,
        contributor_ref="c1",
        group_id=world.group.group_id,
        job_id=world.job.job_id,
        claimed_at=world.now,
    )
    session.add(stale)
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True
    stale.state = "finished"
    stale.reward = 0.0
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False

    deleted_carry = CampaignTask(
        campaign_id=world.ended.campaign_id,
        task_id=uuid4(),
        ordinal=1,
        task_name="org/task1",
        state="finished",
        reward=1.0,
        contributor_user_id=world.user,
        contributor_ref="carried",
        group_id=None,
        claimed_at=None,
        trial_id=None,
    )
    session.add(deleted_carry)
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True
    await session.delete(deleted_carry)
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False


async def test_pg_gate_trips_for_ended_lost_carry(session, users) -> None:
    """Carried tiles whose trial loses counting eligibility trip the PG gate."""
    world = await _seed_campaign_gate_world(session)
    task = Task(
        org="org",
        name="task2",
        digest="sha256:" + "e" * 64,
        contributor_id=world.user,
        title="Task 2",
    )
    session.add(Job(job_id=world.job.job_id))
    session.add(task)
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=world.job.job_id,
        task_id=task.task_id,
        trial_name="trial-2",
        task_name="org/task2",
        agent_name="codex",
        credential_source="platform",
    )
    session.add(trial)
    await session.flush()
    lost_carry = CampaignTask(
        campaign_id=world.ended.campaign_id,
        task_id=task.task_id,
        ordinal=2,
        task_name="org/task2",
        state="finished",
        reward=1.0,
        contributor_user_id=world.user,
        contributor_ref="carried",
        group_id=None,
        claimed_at=None,
        trial_id=trial.trial_id,
    )
    session.add(lost_carry)
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True
    await session.delete(lost_carry)
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False


async def test_pg_gate_trips_for_missing_comparison_verdict(session, users) -> None:
    """Comparisons missing stored verdicts trip the gate until verdicts exist."""
    world = await _seed_campaign_gate_world(session)
    cmp_id = uuid4()
    session.add(
        ComparisonOrigin(comparison_id=cmp_id, baseline_group_id=world.group.group_id)
    )
    world.group.comparison_id = cmp_id
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True

    session.add(
        ComparisonVerdict(
            comparison_id=cmp_id,
            group_id=world.group.group_id,
            measure="pass_rate",
            baseline_group_id=world.group.group_id,
            verdict="no_change",
            tasks=1,
        )
    )
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False


async def test_pg_gate_and_reconcile_expire_overdue_starts_and_claims_offline(
    session, users, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overdue starts and ended-campaign unbound claims expire even with LISTEN down."""
    world = await _seed_campaign_gate_world(session)
    starting = Campaign(
        dataset_id=world.dataset.dataset_id,
        status="starting",
        harness_version="0.157.0",
        created_at=world.now,
        **world.setup_fields,
    )
    unbound_claim = CampaignTask(
        campaign_id=world.ended.campaign_id,
        task_id=uuid4(),
        ordinal=3,
        task_name="org/task3",
        state="claimed",
        contributor_user_id=world.user,
        contributor_ref="c1",
        group_id=None,
        claimed_at=world.now,
    )
    session.add_all([starting, unbound_claim])
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is False

    stale_at = world.now - ABANDONED_AFTER - timedelta(minutes=1)
    # Overdue start alone trips the gate while unbound claim stays fresh.
    starting.created_at = stale_at
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True

    # Overdue unbound claim alone trips the gate while starting reservation stays fresh.
    starting.created_at = world.now
    unbound_claim.claimed_at = stale_at
    await session.flush()
    assert await campaign_reconcile.has_pending_campaign_work(session) is True

    # Both remain overdue across offline LISTEN fallback recovery.
    starting.created_at = stale_at
    await session.flush()

    starting_id, ended_id, task_id = (
        starting.campaign_id,
        world.ended.campaign_id,
        unbound_claim.task_id,
    )
    monkeypatch.setattr(worker_wakes, "_available", False)
    await campaign_reconcile.reconcile_campaigns(session)
    session.expire_all()
    assert await session.get(Campaign, starting_id) is None
    reopened = await session.get(CampaignTask, (ended_id, task_id))
    assert reopened is not None
    assert reopened.state == "open"
    assert reopened.claimed_at is None
    assert reopened.contributor_user_id is None
    assert reopened.join_key is None
    assert await campaign_reconcile.has_pending_campaign_work(session) is False


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield None
