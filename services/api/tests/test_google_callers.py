"""A Google identity token lets in only the refinement service's two accounts."""

import asyncio
import base64
import gc
import json
from typing import Any

import httpx
import jwt
import pytest
from fastapi import HTTPException
from google_identity_support import (
    GOOGLE,
    JOB,
    ORIGIN,
    PUBLISHED,
    SERVICE,
    STRANGER,
    published,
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


class Google:
    """Google's key address: how often it was asked, and what it answers."""

    def __init__(self) -> None:
        """Answer at once with the published key."""
        self.asked = 0
        self.answer: Any = published
        self.let_through = asyncio.Event()
        self.let_through.set()
        self.now = 1000.0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        """Count the call, wait until the test lets it through, and answer."""
        assert str(request.url) == "https://www.googleapis.com/oauth2/v1/certs"
        self.asked += 1
        await self.let_through.wait()
        return self.answer()


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    """A process that has not asked Google yet, on a clock the test moves."""
    google = Google()
    trust_google_key(monkeypatch, google, lambda: google.now)
    return google


def _unreachable() -> httpx.Response:
    """No network."""
    raise httpx.ConnectError("no route")


@pytest.mark.parametrize(
    "answer",
    [
        _unreachable,
        lambda: httpx.Response(
            500, json={"error": "backend"}, headers={"cache-control": "max-age=9"}
        ),
        lambda: published(json={}),
        lambda: published(json=["key-1"]),
        lambda: published(json={"key-1": 5}),
        lambda: httpx.Response(
            200, text="<html>", headers={"cache-control": "max-age=9"}
        ),
    ],
    ids=["no network", "an error", "no keys", "a list", "not a key", "a web page"],
)
async def test_an_answer_without_keys_asks_for_a_retry_and_is_not_kept(google, answer):
    """A good token is never called bad because Google could not be reached, and the
    next caller finds Google back."""
    google.answer = answer
    assert await refusal(f"Bearer {token()}", settings()) == 503
    google.answer = published
    assert await refinement_caller(f"Bearer {token()}", settings()) == "service"
    assert google.asked == 2


async def test_forged_tokens_make_no_call_to_google(google):
    """Anyone can write a token that names the service; once the keys are there, it
    costs Google and the callers behind it nothing, whatever key it names."""
    await refinement_caller(f"Bearer {token()}", settings())
    for forged in (token(key=STRANGER), token(key=STRANGER, kid="key-2")):
        for _ in range(50):
            assert await refusal(f"Bearer {forged}", settings()) == 401
    assert google.asked == 1


@pytest.mark.parametrize(
    ("answer", "heard"), [(published, "service"), (_unreachable, 503)]
)
async def test_callers_who_arrive_together_share_one_call(google, answer, heard):
    """A hundred at once make one call and all hear its answer, a failure too; the
    first of them leaving takes nothing from the others."""

    async def hears() -> Any:
        """The caller this names, or the status it is refused with."""
        try:
            return await refinement_caller(f"Bearer {token()}", settings())
        except HTTPException as refused:
            return refused.status_code

    google.answer = answer
    google.let_through.clear()
    first, *others = [asyncio.create_task(hears()) for _ in range(100)]
    while not google.asked:
        await asyncio.sleep(0)
    first.cancel()
    google.let_through.set()
    assert set(await asyncio.gather(*others)) == {heard}
    assert google.asked == 1


async def test_a_failure_nobody_waits_for_leaves_no_stray_error(google):
    """The one caller left before Google failed; the next one simply asks again."""
    strays: list[str] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: strays.append(context["message"])
    )
    google.answer = _unreachable
    google.let_through.clear()
    caller = asyncio.create_task(refusal(f"Bearer {token()}", settings()))
    while not google.asked:
        await asyncio.sleep(0)
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    google.let_through.set()
    while not google_callers._KEYS._fetching.done():
        await asyncio.sleep(0)
    assert await refusal(f"Bearer {token()}", settings()) == 503
    assert google.asked == 2
    gc.collect()
    assert strays == []


@pytest.mark.parametrize(
    ("headers", "kept"),
    [
        ({"cache-control": "public, max-age=300"}, 300),
        ({"cache-control": "public, max-age=300", "age": "100"}, 200),
        ({"cache-control": "max-age=300", "age": "400"}, 0),
        ({"cache-control": "public"}, 0),
        ({"cache-control": "no-store, max-age=300"}, 0),
        ({"cache-control": "no-cache, max-age=300"}, 0),
        ({}, 0),
    ],
)
async def test_the_keys_are_kept_as_long_as_google_says(google, headers, kept):
    """Google changes its keys, and its answer says when to ask again."""
    google.answer = lambda: published(headers=headers)
    sent = f"Bearer {token()}"
    await refinement_caller(sent, settings())
    if kept:
        google.now += kept - 1
        await refinement_caller(sent, settings())
        assert google.asked == 1
        google.now += 1
    google.answer = lambda: published(json={"key-2": PUBLISHED.decode()})
    assert await refusal(sent, settings()) == 401
    assert google.asked == 2
    renewed = f"Bearer {token(kid='key-2')}"
    assert await refinement_caller(renewed, settings()) == "service"


async def test_google_is_not_waited_for_longer_than_the_sign_in_waits(
    google, monkeypatch
):
    """A silent Google ends in a 503, and the next caller asks again."""
    monkeypatch.setattr(google_callers, "_KEYS_TIMEOUT_SECONDS", 0.01)
    google.let_through.clear()
    assert await refusal(f"Bearer {token()}", settings()) == 503
    google.let_through.set()
    assert await refinement_caller(f"Bearer {token()}", settings()) == "service"


def unsigned(header: str, payload: str | None = None, **claims: Any) -> str:
    """A token anyone can write: this exact *header*, the claims of a good one
    *changed* or this exact *payload*, and no valid signature."""
    good = jwt.decode(token(), options={"verify_signature": False})
    parts = (header, payload or json.dumps({**good, **claims}), "signature")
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
        f"Bearer {unsigned('"RS256"')}",
        f"Bearer {unsigned('5')}",
        f"Bearer {unsigned(NAMED, payload='[]')}",
        f"Bearer {unsigned(NAMED, payload='"text"')}",
        f"Bearer {unsigned(NAMED, payload='5')}",
        f"Bearer {unsigned('{}')}",
        f"Bearer {unsigned(json.dumps({'alg': [], 'kid': 'key-1'}))}",
        f"Bearer {unsigned(json.dumps({'alg': 'ES256', 'kid': 'key-1'}))}",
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
        "header is text",
        "header is a number",
        "payload is a list",
        "payload is text",
        "payload is a number",
        "header is empty",
        "alg is a list",
        "alg is not Google's",
        "kid is a list",
        "header nested too deep",
    ],
)
async def test_a_token_that_names_no_caller_costs_no_call_to_google(google, sent):
    """Anyone can send one, so it is refused before Google's keys are fetched."""
    assert await refusal(sent, settings()) == 401
    assert google.asked == 0
