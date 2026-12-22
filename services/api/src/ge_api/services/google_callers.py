"""Who is calling an internal route, proved by a Google identity token (ADR-0086)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from fastapi import HTTPException, status
from google.auth.exceptions import GoogleAuthError, TransportError
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from ge_api.services.signed_tokens import bearer
from ge_api.settings import ApiSettings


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
    try:
        # Google's keys are fetched on each call: a process keeps no data in memory
        # between requests (Code rule 13), and a job makes only a few calls.
        claims = await asyncio.to_thread(
            _google_claims, bearer(authorization), settings.web_origin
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


def _google_claims(token: str, audience: str) -> Mapping[str, Any]:
    """The claims of a token Google signed for *audience* that has not expired.

    Review note (STA-1381): no clock tolerance is added, since Google sets the token's
    times and the caller's clock plays no part."""
    claims: Mapping[str, Any] = id_token.verify_oauth2_token(token, Request(), audience)
    return claims


def _refused() -> HTTPException:
    """One answer for every token refused, so it never says which check failed."""
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED, "not allowed", {"WWW-Authenticate": "Bearer"}
    )
