"""Shared HTTP connection retention for Google Cloud Storage clients."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import google.cloud.storage as storage
    from google.auth.credentials import Credentials

#: Retained HTTPS connections per GCS client; GcsStorage also bounds calls in flight
#: by it, and the shared blocking pool is this size (principal, 2026-10-21: 10,000).
DEFAULT_HTTP_POOL_SIZE = 10_000


def gcs_client(
    *,
    project: str,
    credentials: Credentials,
    http_pool_size: int = DEFAULT_HTTP_POOL_SIZE,
) -> storage.Client:
    """Keep burst connections reusable without changing SDK retries or admission."""
    import google.cloud.storage as storage

    from ge_core.google_http import GoogleHTTPAdapter

    if http_pool_size < 1:
        raise ValueError("http_pool_size must be positive")
    client = storage.Client(project=project, credentials=credentials)
    client._http.mount("https://", GoogleHTTPAdapter(pool_maxsize=http_pool_size))
    return client
