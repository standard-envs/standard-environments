"""Worker catalog construction shares the configured platform catalog keys."""

from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.settings import get_api_settings
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.models.credential import CredentialProvider
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


@pytest.mark.parametrize(
    ("provider", "catalog_id"),
    [(CredentialProvider.OPENAI, "openai"), (CredentialProvider.GOOGLE, "google")],
)
def test_worker_catalog_uses_configured_platform_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: CredentialProvider,
    catalog_id: str,
) -> None:
    """Credential-less ingestion can use the same configured catalog as the API."""
    configured = get_api_settings().model_copy(
        update={"catalog_keys": {provider: SecretStr("catalog-test-key")}}
    )
    monkeypatch.setattr("ge_worker.service.get_api_settings", lambda: configured)
    services = build_services(Settings(data_dir=tmp_path))

    worker = JobService(async_sessionmaker(), services, WorkerSettings())

    assert worker._model_catalogs.has_platform_key(catalog_id)
