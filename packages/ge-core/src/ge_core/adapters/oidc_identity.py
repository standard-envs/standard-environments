"""WorkOS access-token verification with bounded, client-scoped key discovery."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import NamedTuple
from urllib.parse import urlsplit

import httpx
import jwt

from ge_core.config import IdentitySettings
from ge_core.ports.identity import IdentityUnavailable, Principal, PrincipalRepository

#: One deadline for the whole JWKS fetch; httpx times out per chunk (Macroscope, 239).
_JWKS_DEADLINE_SECONDS = 5.0

logger = logging.getLogger(__name__)


class _VerifiedToken(NamedTuple):
    """A verified token's subject, session, optional email, and active sign-in time."""

    subject: str
    session_id: str
    email: str | None
    authenticated_at: datetime | None = None


def workos_provider(settings: IdentitySettings) -> str:
    client_id = settings.workos_client_id or ""
    issuer = settings.oidc_issuer or ""
    parsed = urlsplit(issuer)
    if not re.fullmatch(r"client_[A-Za-z0-9]+", client_id):
        raise ValueError("OIDC requires a valid WorkOS client ID")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("OIDC requires an explicit trusted HTTPS issuer")
    return f"oidc:{issuer}:{client_id}"


def _email_claim(claims: Mapping[str, object]) -> str | None:
    """The verified `email` the WorkOS JWT template adds, or None when unverified."""
    if claims.get("email_verified") is not True:
        return None
    email = claims.get("email")
    if isinstance(email, str) and 0 < len(email) <= 320:
        return email
    return None


def _auth_time_claim(claims: Mapping[str, object]) -> datetime | None:
    """The signed `auth_time` Unix timestamp as UTC, or None when absent or unusable."""
    raw = claims.get("auth_time")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if (isinstance(raw, float) and not math.isfinite(raw)) or raw <= 0:
        return None
    try:
        return datetime.fromtimestamp(raw, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _with_authenticated_at(
    principal: Principal | None, authenticated_at: datetime | None
) -> Principal | None:
    """Attach the verified interactive sign-in timestamp to *principal* when present."""
    if principal is None or authenticated_at is None:
        return principal
    return principal.model_copy(update={"authenticated_at": authenticated_at})


class OidcIdentity:
    """Verify OIDC credentials and resolve the authenticated account."""

    def __init__(
        self,
        settings: IdentitySettings,
        repository: PrincipalRepository,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure the trusted issuer, key cache and account repository."""
        provider = workos_provider(settings)
        client_id = settings.workos_client_id
        issuer = settings.oidc_issuer
        self._issuer = issuer
        self._audience = settings.oidc_audience
        self._jwks_url = f"https://api.workos.com/sso/jwks/{client_id}"
        self._provider = provider
        self._repository = repository
        self._transport = transport
        self._clock = clock
        self._keys: dict[str, jwt.PyJWK] = {}
        self._expires_at = 0.0
        self._refresh_after = 0.0
        self._discovery_unavailable = False
        self._lock = asyncio.Lock()
        self._key_callers = 0

    @asynccontextmanager
    async def _refresh_lock(self) -> AsyncIterator[None]:
        """Count callers awaiting or holding the existing signing-key lock."""
        self._key_callers += 1
        try:
            async with self._lock:
                yield
        finally:
            self._key_callers -= 1

    async def _key(self, kid: str) -> jwt.PyJWK | None:
        """Resolve a key and distinguish discovery failure from an unknown key."""
        now = self._clock()
        if now < self._expires_at and kid in self._keys:
            return self._keys[kid]
        async with self._refresh_lock():
            now = self._clock()
            if now < self._expires_at and kid in self._keys:
                return self._keys[kid]
            if now < self._refresh_after:
                if self._discovery_unavailable:
                    raise IdentityUnavailable("signing key discovery unavailable")
                return None
            self._refresh_after = now + 30
            self._discovery_unavailable = True
            started = time.perf_counter()
            try:
                async with (
                    asyncio.timeout(_JWKS_DEADLINE_SECONDS),
                    httpx.AsyncClient(
                        transport=self._transport, timeout=5, follow_redirects=False
                    ) as client,
                    client.stream("GET", self._jwks_url) as response,
                ):
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 128_000:
                            raise IdentityUnavailable("invalid signing key response")
                document = json.loads(body)
                rows = document.get("keys") if isinstance(document, dict) else None
                if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
                    raise IdentityUnavailable("invalid signing key response")
                keys: dict[str, jwt.PyJWK] = {}
                for row in rows:
                    if not isinstance(row, dict) or row.get("kty") != "RSA":
                        continue
                    if (
                        row.get("use", "sig") != "sig"
                        or row.get("alg", "RS256") != "RS256"
                    ):
                        continue
                    if "key_ops" in row and "verify" not in row["key_ops"]:
                        continue
                    name = row.get("kid")
                    if not isinstance(name, str) or not name or len(name) > 256:
                        continue
                    if name in keys:
                        raise IdentityUnavailable("invalid signing key response")
                    keys[name] = jwt.PyJWK.from_dict(row, algorithm="RS256")
                self._keys = keys
                self._discovery_unavailable = False
                self._expires_at = self._clock() + 300
            except asyncio.CancelledError:
                # A cancelled fetch must not hold the 30s backoff (Macroscope, 239).
                self._refresh_after = 0.0
                self._discovery_unavailable = False
                raise
            except (
                IdentityUnavailable,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                TypeError,
                jwt.PyJWTError,
            ) as exc:
                logger.warning(
                    "signing_key_refresh_failed %s",
                    json.dumps(
                        {
                            "reason": type(exc).__name__,
                            "elapsed_ms": round(
                                (time.perf_counter() - started) * 1000, 2
                            ),
                            "waiters": self._key_callers > 1,
                        }
                    ),
                )
                if isinstance(exc, IdentityUnavailable):
                    raise
                raise IdentityUnavailable("signing key discovery unavailable") from exc
            return self._keys.get(kid)

    async def authenticate(self, headers: Mapping[str, str]) -> Principal | None:
        """Fail ordinary authentication closed when signing keys are unavailable."""
        try:
            verified = await self._authenticate(headers)
            if verified is None:
                return None
            principal = await self._repository.resolve(
                self._provider,
                verified.subject,
                email=verified.email,
                session_id=verified.session_id,
            )
            return _with_authenticated_at(principal, verified.authenticated_at)
        except IdentityUnavailable:
            return None

    async def authenticate_for_stream(
        self, headers: Mapping[str, str]
    ) -> Principal | None:
        """Distinguish temporary key discovery failure for an already-open stream, and
        look up the account without creating one on first sign-in."""
        verified = await self._authenticate(headers)
        if verified is None:
            return None
        principal = await self._repository.principal_for_identity(
            self._provider, verified.subject, session_id=verified.session_id
        )
        return _with_authenticated_at(principal, verified.authenticated_at)

    async def _authenticate(self, headers: Mapping[str, str]) -> _VerifiedToken | None:
        """Return the verified claims used for principal lookup."""
        authorization = next(
            (
                value
                for name, value in headers.items()
                if name.lower() == "authorization"
            ),
            "",
        )
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or len(parts[1]) > 16_384:
            return None
        token = parts[1]
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if (
                header.get("alg") != "RS256"
                or not isinstance(kid, str)
                or not 1 <= len(kid) <= 256
            ):
                return None
            key = await self._key(kid)
            if key is None:
                return None
            claims = jwt.decode(
                token,
                key=key.key,
                algorithms=["RS256"],
                issuer=self._issuer,
                audience=self._audience,
                options={"require": ["iss", "sub", "sid", "iat", "exp"]},
            )
            subject, session_id = claims["sub"], claims["sid"]
            if not isinstance(subject, str) or not subject or len(subject) > 256:
                return None
            if (
                not isinstance(session_id, str)
                or not session_id
                or len(session_id) > 256
            ):
                return None
        except (jwt.PyJWTError, ValueError, TypeError):
            return None
        return _VerifiedToken(
            subject, session_id, _email_claim(claims), _auth_time_claim(claims)
        )

    async def principal_for(self, user_id: str) -> Principal | None:
        return await self._repository.principal_for(user_id)
