"""Plugin-run cloud clients use the worker's impersonated identity."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from google.auth.credentials import AnonymousCredentials

from ge_worker.plugin_runs import build_plugin_run_deps


@pytest.mark.parametrize("pool_size", [100, 1000])
async def test_named_files_use_worker_credentials(monkeypatch, pool_size):
    """Named cleanup retains worker credentials and the configured transport pool."""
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
        storage=SimpleNamespace(
            bucket="shared-cas", project="storage-project", http_pool_size=pool_size
        ),
        # GcpBatchSettings always carries `project`; None leaves the Batch lane off.
        gcpbatch=SimpleNamespace(
            worker_service_account="worker@example.com", project=None
        ),
        cheaperinference_byok_enabled=False,
    )
    worker = SimpleNamespace(
        plugin_run_project="execution-project",
        plugin_run_service_account="plugin@example.com",
        plugin_run_region="us-east1",
        plugin_run_job="plugin",
    )
    deps = await build_plugin_run_deps(
        worker,
        SimpleNamespace(
            settings=settings,
            secrets=Mock(),
            storage=Mock(),
            gateway_route_lifecycle=None,
        ),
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
    client._http.mount.assert_called_once()
    scheme, adapter = client._http.mount.call_args.args
    assert scheme == "https://"
    assert adapter._pool_maxsize == pool_size


def test_a_batch_plugin_starts_on_the_trial_lanes_type_and_disk():
    """A `gcpbatch` plugin's floor is the trial lane's `machine_type` and boot disk, so
    it sizes up from what trials run on rather than a plugin-only VM row."""
    from google.auth.credentials import AnonymousCredentials

    from ge_worker.plugin_runs import plugin_run_jobs

    worker = SimpleNamespace(
        plugin_run_project="execution-project",
        plugin_run_service_account="plugin@example.com",
        plugin_run_region="us-east1",
        plugin_run_job="plugin",
        plugin_batch_events_topic=None,
    )
    gcpbatch = SimpleNamespace(
        project="batch-project",
        region="us-east1",
        machine_type="n2-standard-4",
        boot_image="batch-cos",
        boot_disk_gb=50,
        network=None,
        subnetwork=None,
        external_ip=False,
        worker_service_account="worker@example.com",
    )
    lanes = plugin_run_jobs(worker, AnonymousCredentials(), gcpbatch)
    shape = lanes._batch._shape
    assert (shape.machine_type, shape.boot_disk_gb) == ("n2-standard-4", 50)
