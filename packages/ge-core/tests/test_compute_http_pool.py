"""Compute clients retain bounded reusable connections and close them on shutdown."""

from unittest.mock import Mock

import pytest
from google.auth.credentials import AnonymousCredentials
from urllib3.connection import HTTPSConnection

from ge_core.gcp_batch.client import GoogleReservationClient
from ge_core.gcp_batch.placement import GoogleCapacityClient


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
