"""The one credential every Batch-lane Google client uses: the impersonated worker."""

from __future__ import annotations

from typing import Any

import google.oauth2.credentials
import pytest
from google.auth import impersonated_credentials

from ge_core.gcp_batch.credentials import CLOUD_PLATFORM_SCOPE, worker_credentials

WORKER = "ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"


def test_the_worker_is_impersonated_from_the_hosts_own_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OQ4: ADC (the VM's runtime account, or a laptop login) is the source; the
    target is the worker account, cloud-platform scoped, for at most an hour."""
    # A real google-auth credential, the type ADC returns.
    source = google.oauth2.credentials.Credentials(token="ya29.host-identity")
    asked: list[Any] = []

    def default(*, scopes: Any) -> tuple[object, str]:
        """Stand in for ADC: record the scopes asked for, return the host identity."""
        asked.append(scopes)
        return source, "general-envs-poc-20260824"

    monkeypatch.setattr("google.auth.default", default)

    credentials = worker_credentials(WORKER)

    assert isinstance(credentials, impersonated_credentials.Credentials)
    assert asked == [(CLOUD_PLATFORM_SCOPE,)]
    # google-auth re-scopes a copy of the source, so the host token identifies it.
    assert credentials._source_credentials.token == source.token  # noqa: SLF001
    assert credentials.service_account_email == WORKER
    assert credentials._target_scopes == [CLOUD_PLATFORM_SCOPE]  # noqa: SLF001
    assert credentials._lifetime == 3600  # noqa: SLF001
