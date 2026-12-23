"""STA-577: WorkOS webhooks, folded deletion/revocation steps, startup sync."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr

from ge_api.services.identity_sync import IdentitySync, InvitationSnapshotStale
from ge_api.settings import ApiSettings
from ge_core.config import IdentitySettings, TemporalSettings
from ge_worker import main as worker_main
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.service import JobService
from ge_worker.workflows.payloads import ReconcileRow
from ge_worker.workflows.reconcile import due_rows


def _service_with_settings(
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_key: str | None,
    client_id: str | None,
    interval_seconds: int = 300,
) -> JobService:
    """Build a minimal `JobService` instance with injected WorkOS settings."""
    service = object.__new__(JobService)
    service._sessionmaker = object()  # type: ignore[assignment]
    service._services = SimpleNamespace(  # type: ignore[assignment]
        settings=SimpleNamespace(identity=IdentitySettings(workos_client_id=client_id))
    )
    api = ApiSettings(
        _env_file=None,
        workos_api_key=SecretStr(api_key) if api_key is not None else None,
        identity_sync_interval_seconds=interval_seconds,
    )
    monkeypatch.setattr(worker_service, "get_api_settings", lambda: api)
    return service


@pytest.mark.parametrize(
    ("api_key", "client_id"),
    [
        (None, "client_01TEST"),
        ("", "client_01TEST"),
        ("   ", "client_01TEST"),
        ("sk_test_synthetic", None),
        ("sk_test_synthetic", ""),
    ],
)
async def test_workos_service_methods_noop_when_credentials_unset(
    monkeypatch: pytest.MonkeyPatch, api_key: str | None, client_id: str | None
) -> None:
    """Deletions, revocations, and startup sync no-op when key or client ID is unset."""
    service = _service_with_settings(monkeypatch, api_key=api_key, client_id=client_id)
    deletions = AsyncMock()
    revocations = AsyncMock()
    full_sync = AsyncMock()
    monkeypatch.setattr(worker_service, "reconcile_deletions", deletions)
    monkeypatch.setattr(worker_service, "reconcile_revocations", revocations)
    monkeypatch.setattr(worker_service, "sync_identities", full_sync)

    assert await service.reconcile_workos_deletions() is None
    assert await service.reconcile_workos_revocations() is None
    assert await service.sync_workos_identities() == 0
    deletions.assert_not_awaited()
    revocations.assert_not_awaited()
    full_sync.assert_not_awaited()


async def test_workos_service_methods_pass_api_interval_and_return_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folded steps return `None` and pass `identity_sync_interval_seconds`."""
    service = _service_with_settings(
        monkeypatch,
        api_key="sk_test_synthetic",
        client_id="client_01TEST",
        interval_seconds=600,
    )
    deletions = AsyncMock(return_value=2)
    revocations = AsyncMock(return_value=3)
    full_sync = AsyncMock(return_value=IdentitySync(deleted=1, revoked=2, filled=4))
    monkeypatch.setattr(worker_service, "reconcile_deletions", deletions)
    monkeypatch.setattr(worker_service, "reconcile_revocations", revocations)
    monkeypatch.setattr(worker_service, "sync_identities", full_sync)

    assert await service.reconcile_workos_deletions() is None
    assert await service.reconcile_workos_revocations() is None
    assert await service.sync_workos_identities() == 7

    assert deletions.await_args is not None
    assert deletions.await_args.kwargs["interval_seconds"] == 600
    assert revocations.await_args is not None
    assert full_sync.await_args is not None
    assert full_sync.await_args.kwargs["interval_seconds"] == 600


@pytest.mark.parametrize("failing", [None, "workos_deletions", "workos_revocations"])
async def test_reconcile_places_workos_steps_after_gateway_sync_and_isolates_failures(
    monkeypatch: pytest.MonkeyPatch, failing: str | None
) -> None:
    """Deletions and revocations run separately right after `gateway_sync_asks`."""
    ran: list[str] = []
    service = AsyncMock()

    async def run_deletions() -> None:
        """Record deletion step and optionally fail."""
        ran.append("workos_deletions")
        if failing == "workos_deletions":
            raise RuntimeError("deletions failed")

    async def run_revocations() -> None:
        """Record revocation step and optionally fail."""
        ran.append("workos_revocations")
        if failing == "workos_revocations":
            raise RuntimeError("revocations failed")

    service.wake_gateway_sync_asks.side_effect = lambda: (
        ran.append("gateway_sync_asks") or 1
    )
    service.reconcile_workos_deletions.side_effect = run_deletions
    service.reconcile_workos_revocations.side_effect = run_revocations
    service.mark_revoked_runs.side_effect = lambda: (
        ran.append("local_recovery") or ([], [])
    )
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.recover_image_build_progress.return_value = 0
    service.reconcile_campaigns_residual.return_value = 0
    service.close_usage_attempts.return_value = 0
    service.close_refinement_jobs.return_value = None
    service.maintain_activity_counts.return_value = 0
    service.wake_run_end_events.return_value = 0
    service.reconcile_remote_lanes.return_value = 2
    service.relaunch_review_runners.return_value = 0
    service.prepare_human_reviews.return_value = 0

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))

    total = await activities.reconcile_remote_lanes()

    assert ran[:4] == [
        "gateway_sync_asks",
        "workos_deletions",
        "workos_revocations",
        "local_recovery",
    ]
    assert total == 3


async def test_sync_workos_identities_at_start_uses_failure_only_backoff() -> None:
    """Startup sync never sleeps on success and backs off on errors or stale epoch."""
    service = AsyncMock()
    service.sync_workos_identities.return_value = 2
    sleep = AsyncMock()

    await worker_main._sync_workos_identities_at_start(service, sleep=sleep)
    sleep.assert_not_awaited()

    service.sync_workos_identities.side_effect = [
        InvitationSnapshotStale("epoch moved"),
        RuntimeError("workos 503"),
        1,
    ]
    await worker_main._sync_workos_identities_at_start(service, sleep=sleep)
    assert [call.args[0] for call in sleep.await_args_list] == [
        worker_main._backoff_delay(0),
        worker_main._backoff_delay(1),
    ]


async def test_open_reconcile_history_with_workos_identity_row_stays_callable() -> None:
    """A pre-deploy `ReconcileWorkflow` row for `workos-identity` still resolves."""
    retired = ReconcileRow("workos-identity", 10, "sync_workos_identities")
    due = due_rows(
        [retired],
        30.0,
        datetime(2026, 12, 7, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 7, 0, 5, 0, tzinfo=UTC),
    )
    assert [row.method for row in due] == ["sync_workos_identities"]

    service = AsyncMock()
    service.sync_workos_identities.return_value = 1
    activities = JobActivities(
        service, AsyncMock(), TemporalSettings(), host_queue=None
    )
    await activities.housekeeping("sync_workos_identities")
    service.sync_workos_identities.assert_awaited_once()


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield uuid4()
