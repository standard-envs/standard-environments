"""HTTP connection reuse for Compute REST clients."""

from typing import Any

from requests.adapters import HTTPAdapter


def compute_rest_transport(client_type: Any, **kwargs: Any) -> Any:
    """Keep up to 100 idle connections per host without pre-opening sockets."""
    transport = client_type.get_transport_class("rest")(**kwargs)
    # Compute exposes no public session option; keep this SDK boundary in one place.
    session = transport._session
    previous = session.get_adapter("https://")
    session.mount("https://", HTTPAdapter(pool_maxsize=100))
    previous.close()
    return transport
