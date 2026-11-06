"""One existing estate sweep repairs missed runner-build notifications."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from ge_core.config import Settings
from ge_worker import runner_build_events as module
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

TOPIC = "projects/runner-project/topics/ge-runner-build-recovery"


async def test_recovery_uses_existing_worker_identity_and_exact_namespace(monkeypatch):
    """The worker publishes a typed hint and receives no signer or build authority."""
    credentials = AsyncMock(return_value=object())
    factory = MagicMock()
    client = factory.return_value
    monkeypatch.setattr(module, "gcp_worker_credentials", credentials)
    monkeypatch.setattr("google.cloud.pubsub_v1.PublisherClient", factory)
    settings = Settings(_env_file=None, deployment_name="prod")
    await module.publish_build_reconcile(TOPIC, settings)
    credentials.assert_awaited_once_with(settings)
    factory.assert_called_once_with(credentials=credentials.return_value)
    client.publish.assert_called_once_with(
        TOPIC,
        b"{}",
        type="ge.runner-build.reconcile",
        deployment="prod",
        project="runner-project",
    )
    client.publish.return_value.result.assert_called_once_with(timeout=20)
    client.stop.assert_called_once()
    client.transport.close.assert_called_once()


async def test_unconfigured_recovery_creates_no_client(monkeypatch):
    """Existing deployments parse and run before the producer-first opt-in."""
    factory = MagicMock()
    monkeypatch.setattr("google.cloud.pubsub_v1.PublisherClient", factory)
    await module.publish_build_reconcile(None, Settings(_env_file=None))
    factory.assert_not_called()
    assert (
        WorkerSettings(build_events_recovery_topic="").build_events_recovery_topic
        is None
    )


@pytest.mark.parametrize(
    "settings",
    [
        {"build_events_recovery_topic": "projects/runner-project/topics/other"},
        {"build_events_recovery_topic": "projects/runner-project/topics/cloud-builds"},
        {"build_events_recovery_topic": TOPIC, "reconcile_interval_seconds": 0},
    ],
)
def test_recovery_configuration_keeps_topic_and_shared_schedule(settings):
    """A configured producer cannot silently lose its namespace or schedule."""
    with pytest.raises(ValidationError):
        WorkerSettings(**settings)


def service():
    """Build only the existing sweep's collaborators, without database or cloud IO."""
    result = JobService.__new__(JobService)
    session = MagicMock()
    session.commit = AsyncMock()
    result._sessionmaker = MagicMock()
    result._sessionmaker.return_value.__aenter__ = AsyncMock(return_value=session)
    result._sessionmaker.return_value.__aexit__ = AsyncMock(return_value=False)
    result._settings = WorkerSettings(
        _env_file=None,
        build_events_recovery_topic=TOPIC,
        reconcile_interval_seconds=300,
    )
    result._services = SimpleNamespace(settings=SimpleNamespace(deployment="prod"))
    result._maybe_reconcile_remote_lanes = AsyncMock()
    result.mark_batch_looks = AsyncMock()
    result.mark_cloud_run_looks = AsyncMock()
    result.collect_refinements = AsyncMock()
    return result


async def test_provider_failure_cannot_prevent_the_runner_build_hint(monkeypatch):
    """The hint is published before any remote provider repair can fail."""
    instance = service()
    publish = AsyncMock()
    monkeypatch.setattr(module, "publish_build_reconcile", publish)
    instance._maybe_reconcile_remote_lanes.side_effect = RuntimeError("provider failed")
    with pytest.raises(RuntimeError, match="provider failed"):
        await instance.reconcile_remote_lanes()
    publish.assert_awaited_once_with(TOPIC, instance._services.settings)


async def test_publish_failure_leaves_other_repair_responsibilities_running(
    monkeypatch,
):
    """A Pub/Sub outage cannot abort the existing remote repair sweep."""
    instance = service()
    monkeypatch.setattr(
        module, "publish_build_reconcile", AsyncMock(side_effect=OSError())
    )
    await instance.reconcile_remote_lanes()
    instance._maybe_reconcile_remote_lanes.assert_awaited_once()
    instance.mark_batch_looks.assert_awaited_once_with(settled=True)
    instance.mark_cloud_run_looks.assert_awaited_once()
    instance.collect_refinements.assert_awaited_once()
