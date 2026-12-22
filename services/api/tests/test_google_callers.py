"""A Google identity token lets in only the refinement service's two accounts."""


import jwt
import pytest
from fastapi import HTTPException
from google.auth.exceptions import TransportError
from google_identity_support import (
    GOOGLE,
    JOB,
    SERVICE,
    STRANGER,
    settings,
    token,
    trust_google_key,
)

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


async def test_unreachable_google_keys_ask_for_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A good token is never called bad because Google could not be reached."""

    def unreachable(*_: object, **__: object) -> None:
        """Fail as the library's transport does with no network."""
        raise TransportError("no route")

    monkeypatch.setattr(google_callers, "Request", lambda: unreachable)
    assert await refusal(f"Bearer {token()}", settings()) == 503
