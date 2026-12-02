"""An isolated development database owns its listing worker without a VM switch."""

from types import SimpleNamespace

import pytest

from ge_api.settings import ApiSettings
from ge_core.config import Settings
from ge_worker.service import JobService


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_isolated_loopback_addresses_enable_the_consumer(host, monkeypatch, tmp_path):
    """Every address the isolated dev database contract accepts activates listing."""
    api = ApiSettings(
        _env_file=None,
        database_url=f"postgresql+asyncpg://ge:ge@{host}:5432/ge_test_dev_alice",
        cloud_sql_instance="",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(
        settings=Settings(
            _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=False
        )
    )

    assert service.cli_model_listing_enabled is True


def test_the_existing_switch_still_enables_the_shared_database(monkeypatch, tmp_path):
    """The deployed VM's explicit switch retains its existing authority."""
    api = ApiSettings(
        _env_file=None,
        database_url="postgresql+asyncpg://ge:ge@localhost/ge",
        cloud_sql_instance="p:r:i",
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: api)
    service = object.__new__(JobService)
    service._services = SimpleNamespace(
        settings=Settings(
            _env_file=None, data_dir=tmp_path, cli_model_listing_enabled=True
        )
    )

    assert service.cli_model_listing_enabled is True
