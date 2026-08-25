"""The HTTP control plane does not require the optional execution binary."""

from pathlib import Path

import pytest
from pydantic import ValidationError

import ge_core.adapters.factory as storage_factory
from ge_api.main import create_app, lifespan
from ge_api.settings import ApiSettings
from ge_api.testing import configure_test_database_url
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import get_settings


async def test_api_only_process_starts_without_harbor(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GE_RUNNER__HARBOR_BIN", str(tmp_path / "not-installed" / "harbor")
    )
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            assert isinstance(app.state.services.runner, LocalHarborRunner)
    finally:
        # Do not leak a Settings object pointing at tmp_path into a later test
        # when collection order or randomization changes.
        get_settings.cache_clear()


async def test_api_process_starts_with_configured_gcs_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed: list[tuple[str, dict[str, object]]] = []

    class RecordingGcsStorage:
        def __init__(self, bucket: str, **kwargs: object) -> None:
            constructed.append((bucket, kwargs))

    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GE_STORAGE__BACKEND", "gcs")
    monkeypatch.setenv("GE_STORAGE__BUCKET", "ticket-119-cas")
    monkeypatch.setenv("GE_STORAGE__PROJECT", "ticket-119-project")
    monkeypatch.setenv(
        "GE_STORAGE__SIGNING_SERVICE_ACCOUNT",
        "storage-signer@example.iam.gserviceaccount.com",
    )
    monkeypatch.setattr(storage_factory, "GcsStorage", RecordingGcsStorage)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            assert isinstance(app.state.services.storage, RecordingGcsStorage)
    finally:
        get_settings.cache_clear()

    assert constructed == [
        (
            "ticket-119-cas",
            {
                "project": "ticket-119-project",
                "signing_service_account": (
                    "storage-signer@example.iam.gserviceaccount.com"
                ),
            },
        )
    ]


def test_test_database_configuration_invalidates_preimported_settings(
    monkeypatch,
) -> None:
    from ge_api.settings import get_api_settings

    monkeypatch.setenv(
        "GE_API_DATABASE_URL", "postgresql+asyncpg://ge:ge@localhost:5432/ge"
    )
    get_api_settings.cache_clear()
    assert get_api_settings().database_url.endswith("/ge")

    configure_test_database_url("postgresql+asyncpg://ge:ge@localhost:5432/ge_test_ci")

    assert get_api_settings().database_url.endswith("/ge_test_ci")


def test_credential_model_catalog_keys_must_be_unique() -> None:
    duplicate = {
        "provider": "openai",
        "kind": "oauth_subscription",
        "choices": ["openai/gpt-5.4"],
    }

    with pytest.raises(ValidationError, match="provider/kind keys must be unique"):
        ApiSettings(credential_model_catalogs=[duplicate, duplicate])
