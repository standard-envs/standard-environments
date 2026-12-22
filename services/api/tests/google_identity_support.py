"""Google identity tokens signed by a test's own key, for the refinement routes."""

import time
from collections.abc import Callable
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from ge_api.services import google_callers
from ge_api.settings import ApiSettings

ORIGIN = "https://app.example"
SERVICE = "service@project.iam.gserviceaccount.com"
JOB = "job@project.iam.gserviceaccount.com"
GOOGLE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
STRANGER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


PUBLISHED = GOOGLE.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
)


def published(**changed: Any) -> httpx.Response:
    """Google's answer: GOOGLE alone, for as long as Google said on 2026-12-22."""
    answer = {
        "json": {"key-1": PUBLISHED.decode()},
        "headers": {"cache-control": "public, max-age=21878, must-revalidate"},
    }
    return httpx.Response(200, **{**answer, **changed})


def trust_google_key(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], Any] = lambda _: published(),
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """A process that has no keys yet and gets Google's *answer* when it asks."""
    keys = google_callers.GoogleKeys(httpx.MockTransport(answer), clock)
    monkeypatch.setattr(google_callers, "_KEYS", keys)


def settings(**changed: str) -> ApiSettings:
    """The API's settings with both accounts and the origin named."""
    named = {
        "web_origin": ORIGIN,
        "refinement_service_account": SERVICE,
        "refinement_job_account": JOB,
    }
    return ApiSettings(_env_file=None, **{**named, **changed})


def token(key: rsa.RSAPrivateKey = GOOGLE, kid: str = "key-1", **changed: Any) -> str:
    """A token with the claims Google's metadata server gives, *changed*."""
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": ORIGIN,
        "azp": "1234567890",
        "sub": "1234567890",
        "email": SERVICE,
        "email_verified": True,
        "iat": now - 60,
        "exp": now + 3540,
    }
    return jwt.encode(
        {**claims, **changed}, key, algorithm="RS256", headers={"kid": kid}
    )
