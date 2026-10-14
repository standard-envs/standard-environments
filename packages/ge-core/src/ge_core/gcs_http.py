"""Shared HTTP connection retention for Google Cloud Storage clients."""

from google.auth.credentials import Credentials
from google.cloud import storage
from requests.adapters import HTTPAdapter

DEFAULT_HTTP_POOL_SIZE = 100


def gcs_client(
    *,
    project: str,
    credentials: Credentials,
    http_pool_size: int = DEFAULT_HTTP_POOL_SIZE,
) -> storage.Client:
    """Keep burst connections reusable without changing SDK retries or admission."""
    if http_pool_size < 1:
        raise ValueError("http_pool_size must be positive")
    client = storage.Client(project=project, credentials=credentials)
    client._http.mount("https://", HTTPAdapter(pool_maxsize=http_pool_size))
    return client
