"""Who is calling an internal route, proved by a Google identity token (ADR-0086)."""

from __future__ import annotations

import asyncio
from collections.abc import Container, Mapping
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from functools import partial
from typing import Any

from fastapi import HTTPException, status
from google.auth import jwt
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from ge_api.services.signed_tokens import bearer
from ge_api.settings import ApiSettings

#: Threads for these checks alone, so waiting for Google holds up no other work; four,
#: like the credential checks in `routers/settings.py` (`_VALIDATION_PROCESS_SLOTS`).
_CHECKS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="google-identity")
#: As long as the app waits for its sign-in provider's keys (`oidc_identity.py`).
_KEYS_TIMEOUT_SECONDS = 5.0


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
        # Google's keys are fetched on each call: a process keeps no data in memory
        # between requests (Code rule 13), and a job makes only a few calls.
        claims = await asyncio.get_running_loop().run_in_executor(
            _CHECKS, _google_claims, token, settings.web_origin
        )
    except TransportError as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Google's keys are unreachable"
        ) from exc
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
        return False
    # Google's library looks both fields up in a dict, which raises on a list.
    if not all(isinstance(header.get(field), str) for field in ("alg", "kid")):
        return False
    return claims.get("aud") == audience and str(claims.get("email")) in accounts


def _google_claims(token: str, audience: str) -> Mapping[str, Any]:
    """The claims of a token Google signed for *audience* that has not expired.

    Review note (STA-1381): no clock tolerance is added; no other token check here has
    one. An app clock that runs behind gives a 401, and the caller may ask again."""
    request = partial(Request(), timeout=_KEYS_TIMEOUT_SECONDS)
    claims: Mapping[str, Any] = id_token.verify_oauth2_token(token, request, audience)
    return claims


def _refused() -> HTTPException:
    """One answer for every token refused, so it never says which check failed."""
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, "not allowed", {"WWW-Authenticate": "Bearer"}
    )
