"""Compute clients retain bounded reusable connections and close them on shutdown."""

from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud import compute_v1  # noqa: F401
from urllib3.connection import HTTPSConnection

from ge_core.gcp_batch.client import GoogleReservationClient
from ge_core.gcp_batch.placement import GoogleCapacityClient

# Pre-load the Compute SDK at collection so its one-time import is not charged to
# the first test that builds a client.


@pytest.mark.parametrize("kind", [GoogleCapacityClient, GoogleReservationClient])
async def test_compute_pool_size_and_shutdown(kind):
    """Every Compute transport caches up to 100 connections and releases its pool."""
    client = kind(project="test", credentials=AnonymousCredentials())
    clients = (
        [client._regions, client._machine_types, client._projects, client._accelerators]
        if isinstance(client, GoogleCapacityClient)
        else [client._client]
    )
    connections = []
    try:
        for sdk in clients:
            session = sdk.transport._session
            adapter = session.get_adapter("https://compute.googleapis.com")
            pool = adapter.poolmanager.connection_from_url(
                "https://compute.googleapis.com"
            )
            assert pool.pool.maxsize == 100
            assert pool.num_connections == 0
            assert pool.block is False
            pool._get_conn().close()
            connection = Mock(spec=HTTPSConnection)
            connections.append(connection)
            pool._put_conn(connection)
            connection.close.assert_not_called()
            del pool
    finally:
        await client.close()
    for connection in connections:
        connection.close.assert_called_once()


def test_pool_resize_preserves_existing_adapter_settings():
    """Resizing keeps an installed TLS adapter and its retry and SSL settings."""
    from types import SimpleNamespace

    from requests import Session
    from requests.adapters import HTTPAdapter

    from ge_core.gcp_batch.transport import compute_rest_transport

    session = Session()
    adapter = HTTPAdapter(max_retries=3)
    tls_context = object()
    adapter.poolmanager.connection_pool_kw["ssl_context"] = tls_context
    session.mount("https://", adapter)
    transport = SimpleNamespace(_session=session)
    sdk = Mock()
    sdk.get_transport_class.return_value.return_value = transport
    try:
        assert compute_rest_transport(sdk) is transport
        assert session.get_adapter("https://") is adapter
        assert adapter.max_retries.total == 3
        assert adapter.poolmanager.connection_pool_kw["ssl_context"] is tls_context
        assert adapter.poolmanager.connection_pool_kw["maxsize"] == 100
        assert adapter.__getstate__()["_pool_maxsize"] == 100
    finally:
        session.close()
