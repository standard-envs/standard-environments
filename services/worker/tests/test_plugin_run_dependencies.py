"""Plugin-run cloud clients use the worker's impersonated identity."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from google.auth.credentials import AnonymousCredentials

from ge_worker.plugin_runs import build_plugin_run_deps


async def test_named_files_use_worker_credentials(monkeypatch):
    """Named file cleanup uses the same impersonated credentials as job control."""
    credentials = AnonymousCredentials()
    monkeypatch.setattr(
        "ge_core.adapters.factory.gcp_worker_credentials",
        AsyncMock(return_value=credentials),
    )
    client = Mock()
    client_type = Mock(return_value=client)
    named_type = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", client_type)
    monkeypatch.setattr("ge_core.gcp_batch.objects.GcsNamedObjectStore", named_type)
    settings = SimpleNamespace(
        storage=SimpleNamespace(bucket="shared-cas", project="storage-project"),
        gcpbatch=SimpleNamespace(worker_service_account="worker@example.com"),
    )
    worker = SimpleNamespace(
        plugin_run_project="execution-project",
        plugin_run_service_account="plugin@example.com",
        plugin_run_region="us-east1",
        plugin_run_job="plugin",
    )
    deps = await build_plugin_run_deps(
        worker,
        SimpleNamespace(settings=settings, secrets=Mock(), storage=Mock()),
        Mock(),
        Mock(),
    )
    assert deps is not None
    client_type.assert_called_once_with(
        project="storage-project", credentials=credentials
    )
    named_type.assert_called_once_with(
        "shared-cas", project="storage-project", client=client
    )
