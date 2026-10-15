"""HTTP connection reuse for Compute REST clients."""

from typing import Any


def compute_rest_transport(client_type: Any, **kwargs: Any) -> Any:
    """Keep up to 100 idle connections per host without pre-opening sockets."""
    transport = client_type.get_transport_class("rest")(**kwargs)
    # Configure before any requests; retain the SDK's adapter and TLS settings.
    adapter = transport._session.get_adapter("https://")
    adapter._pool_maxsize = 100
    adapter.poolmanager.connection_pool_kw["maxsize"] = 100
    return transport
