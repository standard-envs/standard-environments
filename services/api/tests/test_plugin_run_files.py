"""Shared plugin-file readers retain the configured storage transport pool."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from ge_api.plugin_run_files import plugin_run_files
from ge_core.config import StorageSettings


@pytest.mark.parametrize("pool_size", [100, 1000])
async def test_shared_named_files_forward_pool_size_and_close(monkeypatch, pool_size):
    """The shared provider forwards overrides and closes its store after use."""
    store = Mock(close=AsyncMock())
    named_type = Mock(return_value=store)
    monkeypatch.setattr("ge_api.plugin_run_files.GcsNamedObjectStore", named_type)
    services = SimpleNamespace(
        settings=SimpleNamespace(
            storage=StorageSettings(
                bucket="shared-cas", project="storage-project", http_pool_size=pool_size
            )
        )
    )
    provider = plugin_run_files(services)
    assert await anext(provider) is store
    named_type.assert_called_once_with(
        "shared-cas", project="storage-project", http_pool_size=pool_size
    )
    await provider.aclose()
    store.close.assert_awaited_once()
