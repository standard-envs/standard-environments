"""Who is calling an internal route, proved by a Google identity token (ADR-0086)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Container, Mapping
from enum import StrEnum
from typing import Annotated, Any

import httpx
from fastapi import HTTPException, status
from google.auth import jwt
from google.auth.exceptions import GoogleAuthError
from pydantic import Field, TypeAdapter

from ge_api.services.signed_tokens import bearer
from ge_api.settings import ApiSettings

#: Where Google publishes the keys it signs identity tokens with, by key id.
_KEYS_URL = "https://www.googleapis.com/oauth2/v1/certs"
#: The two names Google gives itself as the issuer.
_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_PUBLISHED: TypeAdapter[dict[str, str]] = TypeAdapter(
    Annotated[dict[str, str], Field(min_length=1)]
)
#: As long as the app waits for its sign-in provider's keys (`oidc_identity.py`).
_KEYS_TIMEOUT_SECONDS = 5.0


class GoogleKeysUnavailable(Exception):
    """Google gave no keys, so no token can be called good or bad."""


class GoogleKeys:
    """Google's public keys, kept only as long as its answer allows. No application data
    (Code rule 13): no stored row owns them, as with WorkOS's in `oidc_identity.py`."""

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start with no keys; the first caller fetches them."""
        self._transport = transport
        self._clock = clock
        self._keys: dict[str, str] = {}
        self._fresh_until = 0.0
        self._fetching: asyncio.Task[dict[str, str]] | None = None

    async def current(self) -> Mapping[str, str]:
        """The keys Google publishes now. Callers who arrive during a fetch share it and
        its failure, which is not kept: the next caller fetches again."""
        if self._clock() < self._fresh_until:
            return self._keys
        if self._fetching is None or self._fetching.done():
            self._fetching = asyncio.create_task(self._fetch())
            # Its failure counts as read, also when every caller has left by then.
            self._fetching.add_done_callback(lambda t: t.cancelled() or t.exception())
        # A caller who leaves must not end the fetch the others wait for.
        return await asyncio.shield(self._fetching)

    async def _fetch(self) -> dict[str, str]:
        """Ask Google, and keep a usable answer until it runs out."""
        asked_at = self._clock()
        try:
            async with (
                asyncio.timeout(_KEYS_TIMEOUT_SECONDS),
                httpx.AsyncClient(transport=self._transport) as client,
            ):
                answer = (await client.get(_KEYS_URL)).raise_for_status()
            keys = _PUBLISHED.validate_json(answer.content)
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            raise GoogleKeysUnavailable("Google's keys are unreachable") from exc
        self._keys, self._fresh_until = keys, asked_at + _seconds_fresh(answer.headers)
        return keys


_KEYS = GoogleKeys()


def _seconds_fresh(headers: httpx.Headers) -> int:
    """How long an answer may still be used, by its `Cache-Control` and `Age`; 0 when it
    does not say, so nothing is kept on a guess."""
    control = headers.get("cache-control", "").lower()
    allowed = re.search(r"\bmax-age=(\d+)", control)
    if allowed is None or "no-store" in control or "no-cache" in control:
        return 0
    age = headers.get("age", "0")
    return int(allowed[1]) - int(age) if age.isdecimal() else 0


class RefinementCaller(StrEnum):
    """The two Google accounts of the refinement service that may call the app."""

    SERVICE = "service"
    JOB = "job"


async def refinement_caller(
    authorization: str, settings: ApiSettings
) -> RefinementCaller:
    """Which of the two accounts sent *authorization*, made out to this app's origin;
    404 while a setting is empty, 401 for any other token, 503 without Google's keys."""
    accounts = {
        settings.refinement_service_account: RefinementCaller.SERVICE,
        settings.refinement_job_account: RefinementCaller.JOB,
    }
    if "" in accounts or not settings.web_origin:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    token = bearer(authorization)
    if not _names_a_caller(token, settings.web_origin, accounts):
        raise _refused()
    try:
        claims = _google_claims(token, settings.web_origin, await _KEYS.current())
    except GoogleKeysUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except (GoogleAuthError, ValueError) as exc:
        raise _refused() from exc
    caller = accounts.get(str(claims.get("email")))
    if caller is None or claims.get("email_verified") is not True:
        raise _refused()
    return caller


def _names_a_caller(token: str, audience: str, accounts: Container[str]) -> bool:
    """Whether *token* says it is one of *accounts* calling *audience*. Nothing is
    proved here: it keeps every other token from costing a call to Google."""
    try:
        header, claims = jwt.decode_header(token), jwt.decode(token, verify=False)
    except (ValueError, RecursionError):
        # Also a header or payload that is no JSON object: the library refuses it here.
        return False
    # Google signs with RS256 alone; its library raises on a key of another kind, and on
    # a key id that is no text.
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        return False
    return claims.get("aud") == audience and str(claims.get("email")) in accounts


def _google_claims(
    token: str, audience: str, keys: Mapping[str, str]
) -> Mapping[str, Any]:
    """The claims of a token Google signed for *audience* that has not expired.

    Review note (STA-1381): no clock tolerance is added; no other token check here has
    one. An app clock that runs behind gives a 401, and the caller may ask again."""
    # A key id that is not in Google's list is refused here, with no new fetch.
    claims: Mapping[str, Any] = jwt.decode(token, certs=keys, audience=audience)
    if claims.get("iss") not in _ISSUERS:
        raise ValueError("another issuer")
    return claims


def _refused() -> HTTPException:
    """One answer for every token refused, so it never says which check failed."""
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, "not allowed", {"WWW-Authenticate": "Bearer"}
    )
