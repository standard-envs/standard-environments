"""A Google identity token lets in only the refinement service's two accounts."""

import asyncio
import base64
import json
import threading
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from fastapi import HTTPException
from google.auth.exceptions import TransportError
from google_identity_support import (
    GOOGLE,
    JOB,
    ORIGIN,
    SERVICE,
    STRANGER,
    settings,
    token,
    trust_google_key,
)
from pydantic import ValidationError

from ge_api.services import google_callers
from ge_api.services.google_callers import RefinementCaller, refinement_caller
from ge_api.settings import ApiSettings


@pytest.fixture(autouse=True)
def google_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Google's published keys hold the test's one key."""
    trust_google_key(monkeypatch)


async def refusal(authorization: str, config: ApiSettings) -> int:
    """The status *authorization* is refused with."""
    with pytest.raises(HTTPException) as refused:
        await refinement_caller(authorization, config)
    return refused.value.status_code


@pytest.mark.parametrize(
    ("email", "caller"),
    [(SERVICE, RefinementCaller.SERVICE), (JOB, RefinementCaller.JOB)],
)
async def test_each_account_is_told_apart(email: str, caller: RefinementCaller) -> None:
    """The routes only one of the two may call rely on which one this names."""
    sent = f"Bearer {token(email=email)}"
    assert await refinement_caller(sent, settings()) is caller


@pytest.mark.parametrize(
    "sent",
    [
        "",
        "Bearer not-a-token",
        f"Basic {token()}",
        f"Bearer {token(key=STRANGER)}",
        f"Bearer {token(aud='https://other.example')}",
        f"Bearer {token(iss='https://issuer.example')}",
        f"Bearer {token(iat=1_700_000_000, exp=1_700_003_600)}",
        f"Bearer {token(email='other@project.iam.gserviceaccount.com')}",
        f"Bearer {token(email_verified=False)}",
    ],
    ids=[
        "none",
        "garbage",
        "not a bearer",
        "signed by another key",
        "made out to another app",
        "another issuer",
        "expired",
        "another account",
        "unverified email",
    ],
)
async def test_any_other_token_is_refused(sent: str) -> None:
    """Each differs from an accepted token in one way."""
    assert await refusal(sent, settings()) == 401


async def test_a_token_without_an_email_is_refused() -> None:
    """A machine asked for the short token format sends no email."""
    claims = jwt.decode(token(), options={"verify_signature": False})
    del claims["email"], claims["email_verified"]
    short = jwt.encode(claims, GOOGLE, algorithm="RS256", headers={"kid": "key-1"})
    assert await refusal(f"Bearer {short}", settings()) == 401


@pytest.mark.parametrize(
    "unset", ["web_origin", "refinement_service_account", "refinement_job_account"]
)
async def test_an_unset_deployment_has_no_such_route(unset: str) -> None:
    """A copy of the app with no refinement service answers 404 to a good token."""
    assert await refusal(f"Bearer {token()}", settings(**{unset: ""})) == 404


def test_one_account_for_both_callers_is_refused() -> None:
    """The service could then do only what a job may, so the app does not start."""
    with pytest.raises(ValidationError) as refused:
        settings(refinement_job_account=SERVICE)
    told = str(refused.value)
    assert "GE_API_REFINEMENT_SERVICE_ACCOUNT" in told
    assert "GE_API_REFINEMENT_JOB_ACCOUNT" in told


async def test_unreachable_google_keys_ask_for_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A good token is never called bad because Google could not be reached."""

    def unreachable(*_: object, **__: object) -> None:
        """Fail as the library's transport does with no network."""
        raise TransportError("no route")

    monkeypatch.setattr(google_callers, "Request", lambda: unreachable)
    assert await refusal(f"Bearer {token()}", settings()) == 503


def unsigned(header: str, **claims: Any) -> str:
    """A token anyone can write: this exact *header*, the claims of a good one
    *changed*, and no valid signature."""
    good = jwt.decode(token(), options={"verify_signature": False})
    parts = (header, json.dumps({**good, **claims}), "signature")
    return ".".join(
        base64.urlsafe_b64encode(part.encode()).decode().rstrip("=") for part in parts
    )


NAMED = '{"alg": "RS256", "kid": "key-1"}'


@pytest.mark.parametrize(
    "sent",
    [
        "",
        "Bearer not-a-token",
        "Bearer a.b.c",
        "Bearer \u00e9.\u00e9.\u00e9",
        f"Bearer {unsigned(NAMED, aud='https://other.example')}",
        f"Bearer {unsigned(NAMED, aud=[ORIGIN])}",
        f"Bearer {unsigned(NAMED, email='other@project.iam.gserviceaccount.com')}",
        f"Bearer {unsigned(NAMED, email=[SERVICE])}",
        f"Bearer {unsigned('[]')}",
        f"Bearer {unsigned('{}')}",
        f"Bearer {unsigned(json.dumps({'alg': [], 'kid': 'key-1'}))}",
        f"Bearer {unsigned(json.dumps({'alg': 'RS256', 'kid': ['x']}))}",
        f"Bearer {unsigned('[' * 100_000)}",
    ],
    ids=[
        "none",
        "garbage",
        "three empty parts",
        "not ascii",
        "another app",
        "a list of apps",
        "another account",
        "a list of accounts",
        "header is a list",
        "header is empty",
        "alg is a list",
        "kid is a list",
        "header nested too deep",
    ],
)
async def test_a_token_that_names_no_caller_costs_no_call_to_google(
    monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    """Anyone can send one, so it is refused before Google's keys are fetched."""
    asked: list[object] = []
    monkeypatch.setattr(
        google_callers, "Request", lambda: lambda *url, **_: asked.append(url)
    )
    assert await refusal(sent, settings()) == 401
    assert asked == []


async def test_waiting_for_google_holds_up_no_other_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many forged tokens wait for Google's keys at once, more than the shared thread
    pool holds; the API's other work on that pool still runs."""
    release = threading.Event()
    waits: list[object] = []

    def slow(*_: object, timeout: object = None, **__: object) -> SimpleNamespace:
        """Google's keys, once the test lets them through."""
        waits.append(timeout)
        release.wait(10)
        return SimpleNamespace(status=200, data=b"{}")

    monkeypatch.setattr(google_callers, "Request", lambda: slow)
    forged = f"Bearer {token(key=STRANGER)}"
    senders = [asyncio.create_task(refusal(forged, settings())) for _ in range(64)]
    try:
        await asyncio.sleep(0)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 2) == "ran"
    finally:
        release.set()
    assert set(await asyncio.gather(*senders)) == {401}
    assert set(waits) == {5.0}
