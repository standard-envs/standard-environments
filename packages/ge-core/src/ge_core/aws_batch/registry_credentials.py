"""Repository-only, expiring credentials for the two AWS image pull sites."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import google.auth
from botocore.exceptions import ClientError
from google.auth import aws, impersonated_credentials
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from ge_core.aws_batch.client import AwsClients
from ge_core.gcp_batch.credentials import CLOUD_PLATFORM_SCOPE


@dataclass(frozen=True)
class PullToken:
    value: str
    expires_at: datetime


class PhaseCredentialsSupplier(aws.AwsSecurityCredentialsSupplier):
    def __init__(self, session: Any):
        self.session = session

    def get_aws_region(self, context, request):
        return self.session.region_name

    def get_aws_security_credentials(self, context, request):
        credentials = self.session.get_credentials()
        if credentials is None or credentials.method != "container-role":
            raise RuntimeError(
                "registry federation requires ECS phase-role credentials"
            )
        frozen = credentials.get_frozen_credentials()
        return aws.AwsSecurityCredentials(
            frozen.access_key, frozen.secret_key, frozen.token
        )


def phase_credentials(session: Any, audience: str, puller: str) -> Any:
    if not os.environ.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"):
        raise RuntimeError("registry federation requires the ECS credential endpoint")
    return aws.Credentials(
        audience=audience,
        subject_token_type="urn:ietf:params:aws:token-type:aws4_request",
        aws_security_credentials_supplier=PhaseCredentialsSupplier(session),
        service_account_impersonation_url=(
            f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{puller}:generateAccessToken"
        ),
        scopes=[CLOUD_PLATFORM_SCOPE],
    )


def _keyless(credentials: Any) -> None:
    if isinstance(credentials, service_account.Credentials):
        raise ValueError("registry pulls require keyless Google credentials")
    source = getattr(credentials, "_source_credentials", None)
    if source is not None:
        _keyless(source)


_SOURCE_LOCK = threading.Lock()
_SOURCE: list[Any] = []


def forget_source_credentials() -> None:
    """Test seam: drop the per-process ambient-credential cache."""
    with _SOURCE_LOCK:
        _SOURCE.clear()


def _source_credentials() -> Any:
    """Ambient credentials resolved once per process; a fresh `google.auth.default()`
    per mint re-warned about SDK user credentials on every call. No quota project is
    derived: billing the puller's project needs `serviceusage.services.use` there."""
    with _SOURCE_LOCK:
        if not _SOURCE:
            source, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
            _keyless(source)
            _SOURCE.append(source)
        return _SOURCE[0]


def worker_credentials(puller: str) -> Any:
    return impersonated_credentials.Credentials(
        source_credentials=_source_credentials(),
        target_principal=puller,
        target_scopes=[CLOUD_PLATFORM_SCOPE],
        lifetime=3600,
    )


def refresh_token(
    credentials: Any, *, request_timeout: float | None = None
) -> PullToken:
    request = Request()
    credentials.refresh(
        request
        if request_timeout is None
        else partial(request, timeout=request_timeout)
    )
    if not credentials.token or credentials.expiry is None:
        raise RuntimeError("registry identity did not return an expiring token")
    return PullToken(str(credentials.token), credentials.expiry.replace(tzinfo=UTC))


#: `_ensure` keeps a stored secret only while it has more than this left; a cached
#: token is reused only while it clears the same bar plus a buffer (PR 358 round 1).
SECRET_FRESHNESS_FLOOR = timedelta(minutes=20)
MINT_MINIMUM_LIFETIME = timedelta(minutes=10)
TOKEN_REUSE_MARGIN = SECRET_FRESHNESS_FLOOR + timedelta(minutes=2)


class WorkerTokenSource:
    """One impersonated pull token per source, reused until `TOKEN_REUSE_MARGIN`
    before expiry instead of a new IAM mint (and ADC resolve) on every call."""

    def __init__(
        self, puller: str, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ):
        self.puller = puller
        self._clock = clock
        self._token: PullToken | None = None
        self._lock = asyncio.Lock()

    async def __call__(self) -> PullToken:
        async with self._lock:
            cached = self._token
            if (
                cached is not None
                and cached.expires_at > self._clock() + TOKEN_REUSE_MARGIN
            ):
                return cached
            token = await asyncio.to_thread(
                lambda: refresh_token(worker_credentials(self.puller))
            )
            self._token = token
            return token


class RegistryCredentials:
    def __init__(
        self,
        clients: AwsClients,
        *,
        mint: Callable[[], Awaitable[PullToken]],
        lock: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.clients, self.mint, self.lock, self.clock = clients, mint, lock, clock

    async def ensure(self, region: str, secret: str) -> None:
        if self.lock is None:
            raise RuntimeError("registry credential maintenance requires a worker lock")
        async with self.lock():
            await self._ensure(region, secret)

    async def _ensure(self, region: str, secret: str) -> None:
        try:
            response = await self.clients.call(
                "secretsmanager", region, "get_secret_value", SecretId=secret
            )
            data = json.loads(response["SecretString"])
            expires = datetime.fromisoformat(data["expires_at"])
            if (
                data.get("username") == "oauth2accesstoken"
                and data.get("password")
                and expires > self.clock() + SECRET_FRESHNESS_FLOOR
            ):
                return
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        except (ValueError, KeyError, TypeError):
            pass
        token = await self.mint()
        if token.expires_at < self.clock() + MINT_MINIMUM_LIFETIME:
            raise RuntimeError("registry token has insufficient remaining lifetime")
        await self.clients.call(
            "secretsmanager",
            region,
            "put_secret_value",
            SecretId=secret,
            SecretString=json.dumps(
                {
                    "username": "oauth2accesstoken",
                    "password": token.value,
                    "expires_at": token.expires_at.isoformat(),
                }
            ),
        )
