"""The HTTPS adapter for Google sessions that open many connections."""

from __future__ import annotations

import ssl
import threading
from typing import Any

from requests import adapters
from urllib3.util.ssl_ import create_urllib3_context


class GoogleHTTPAdapter(adapters.HTTPAdapter):
    """Requests' adapter, except its connections share one default TLS context: stock
    requests parses the whole certificate list again for each new connection."""

    def __init__(self, **kwargs: Any) -> None:
        """Take `HTTPAdapter`'s arguments; the list is parsed on first use."""
        self._default_context: ssl.SSLContext | None = None
        self._context_lock = threading.Lock()
        super().__init__(**kwargs)

    def _shared_context(self) -> ssl.SSLContext:
        """The context urllib3 makes by default, holding requests' default list."""
        with self._context_lock:
            if self._default_context is None:
                context = create_urllib3_context(cert_reqs=ssl.CERT_REQUIRED)
                context.load_verify_locations(adapters.DEFAULT_CA_BUNDLE_PATH)
                self._default_context = context
            return self._default_context

    def build_connection_pool_key_attributes(
        self, request: Any, verify: Any, cert: Any = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Give default requests the shared context. A chosen bundle, a client
        certificate or `verify=False` gets a pool without it, as in requests."""
        host, pool = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True and cert is None:
            pool["ssl_context"] = self._shared_context()
        return host, pool

    def cert_verify(self, conn: Any, url: str, verify: Any, cert: Any) -> None:
        """Name no bundle on a pool whose shared context holds it, not even briefly:
        threads share the pool, and a connection opened then would parse it again."""
        if verify is True and cert is None:
            conn.cert_reqs = "CERT_REQUIRED"
            # An HTTPS proxy's handshake never gets the shared context, only this path.
            if conn.proxy is not None and conn.proxy.scheme == "https":
                conn.ca_certs = adapters.DEFAULT_CA_BUNDLE_PATH
        else:
            super().cert_verify(conn, url, verify, cert)
