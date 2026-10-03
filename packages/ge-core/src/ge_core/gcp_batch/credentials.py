"""One credential for every Google client the Batch lane builds: the worker account,
impersonated from this host's own identity, so no key exists to leak (OQ4)."""

from __future__ import annotations

from typing import Any

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def worker_credentials(service_account: str) -> Any:
    """Short-lived `service_account` credentials that re-mint themselves on expiry."""
    import google.auth
    from google.auth import impersonated_credentials

    source, _ = google.auth.default(scopes=(CLOUD_PLATFORM_SCOPE,))
    return impersonated_credentials.Credentials(
        source_credentials=source,
        target_principal=service_account,
        target_scopes=[CLOUD_PLATFORM_SCOPE],
        lifetime=3600,
    )
