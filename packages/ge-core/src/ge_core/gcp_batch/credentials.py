"""One service-account credential bootstrap for every Google client we build."""

from __future__ import annotations

from typing import Any

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


def service_account_credentials(credentials_info: dict[str, Any]) -> Any:
    from google.oauth2 import service_account

    return service_account.Credentials.from_service_account_info(
        credentials_info, scopes=(CLOUD_PLATFORM_SCOPE,)
    )
