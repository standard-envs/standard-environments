"""GCS transports retain burst connections rather than discarding them."""

import logging

import google.auth
import pytest
from google.auth.credentials import AnonymousCredentials

from ge_core.adapters.gcs_storage import GcsStorage
from ge_core.gcp_batch.objects import GcsNamedObjectStore
from ge_core.gcs_http import DEFAULT_HTTP_POOL_SIZE


@pytest.mark.parametrize("store_type", [GcsStorage, GcsNamedObjectStore])
def test_native_storage_retains_a_32_connection_burst(store_type, monkeypatch, caplog):
    """Exercise the SDK's real urllib3 pool without making network requests."""
    monkeypatch.setattr(
        google.auth, "default", lambda **kwargs: (AnonymousCredentials(), "test")
    )
    monkeypatch.setattr(GcsStorage, "_validate_bucket", lambda self: None)
    store = store_type("test-bucket", project="test-project")
    session = store._client._http
    adapter = session.get_adapter("https://storage.googleapis.com/")
    pool = adapter.poolmanager.connection_from_url("https://storage.googleapis.com/")
    try:
        connections = [pool._get_conn() for _ in range(32)]
        with caplog.at_level(logging.WARNING, logger="urllib3.connectionpool"):
            for connection in connections:
                pool._put_conn(connection)
        assert "Connection pool is full" not in caplog.text
        assert pool.pool.maxsize == DEFAULT_HTTP_POOL_SIZE
    finally:
        store._client.close()


@pytest.mark.parametrize("backend", ["application", "vault"])
def test_configured_pool_size_reaches_storage_factories(monkeypatch, tmp_path, backend):
    """An environment override changes the real SDK pool without opening sockets."""
    from ge_core.adapters.factory import build_object_storage, build_secret_store
    from ge_core.adapters.kms_secrets import KmsSecretStore
    from ge_core.config import SecretsBackend, SecretsSettings, Settings

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GE_STORAGE__HTTP_POOL_SIZE", "1000")
    monkeypatch.setattr(
        google.auth, "default", lambda **kwargs: (AnonymousCredentials(), "test")
    )
    monkeypatch.setattr(GcsStorage, "_validate_bucket", lambda self: None)
    settings = Settings(
        secrets=SecretsSettings(
            backend=SecretsBackend.KMS,
            kms_key="projects/p/locations/us-east1/keyRings/test/cryptoKeys/vault",
            vault_bucket="test-vault",
        ),
        storage={
            "backend": "gcs",
            "bucket": "test-bucket",
            "project": "test-project",
            "signing_service_account": "signer@example.test",
        },
    )
    store: GcsStorage | GcsNamedObjectStore
    if backend == "vault":
        vault = build_secret_store(settings)
        assert isinstance(vault, KmsSecretStore)
        assert isinstance(vault._objects, GcsNamedObjectStore)
        store = vault._objects
    else:
        application = build_object_storage(settings)
        assert isinstance(application, GcsStorage)
        store = application
    try:
        adapter = store._client._http.get_adapter("https://storage.googleapis.com/")
        assert adapter.poolmanager.connection_pool_kw["maxsize"] == 1000
        assert adapter.poolmanager.connection_pool_kw["block"] is False
        assert adapter.max_retries.total == 0
        if backend == "application":
            from ge_core import storage_stream

            # Recording the size must not start the process executor. A live
            # pool at 1000 would reject the default store the later files build.
            assert storage_stream._BLOCKING_POOL is None
            assert storage_stream._BLOCKING_POOL_SIZE == 1000
    finally:
        store._client.close()
        if backend == "vault":
            assert isinstance(vault, KmsSecretStore)
            vault._session.close()


@pytest.mark.parametrize("size", [0, -1])
def test_invalid_pool_sizes_are_rejected(size):
    """Refuse pool sizes that cannot retain any connections."""
    from pydantic import ValidationError

    from ge_core.config import StorageSettings
    from ge_core.gcs_http import gcs_client

    with pytest.raises(ValidationError):
        StorageSettings(http_pool_size=size)
    with pytest.raises(ValueError, match="http_pool_size must be positive"):
        gcs_client(
            project="test-project",
            credentials=AnonymousCredentials(),
            http_pool_size=size,
        )
